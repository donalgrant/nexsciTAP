#!/bin/bash
# Create or update the fleet stack (deploy/fleet/stack.yaml):  the build of releases and the fleet view.
# Packages the view's function, uploads its page, and writes the list of instances it reads
# (instances.json in the fleet bucket) from the fork's instances/*.json.
#
#   deploy.sh
#
# Environment:  STACK (aiab-fleet), ADMIN_CIDR (keep the stack's;  134.4.0.0/16,131.215.0.0/16 at first),
# DOMAIN_NAME and CERTIFICATE_ARN (the view's own name and its certificate in us-east-1;  keep the
# stack's), AWS_PROFILE, AWS_REGION.  FORCE=1 deploys a clone that is not level with GitHub.
set -euo pipefail
cd "$(dirname "$0")"
STACK=${STACK:-aiab-fleet}

if [ "${FORCE:-}" != 1 ]; then
    branch=$(git rev-parse --abbrev-ref HEAD)
    git fetch --quiet origin "$branch" || { echo "Cannot reach GitHub;  FORCE=1 to deploy anyway." >&2; exit 1; }
    [ "$(git rev-list --count "HEAD..origin/$branch")" = 0 ] || { echo "This clone is behind GitHub:  git pull --ff-only" >&2; exit 1; }
    if [ "$(git rev-list --count "origin/$branch..HEAD")" != 0 ] || [ -n "$(git status --porcelain --untracked-files=no -- . ../../instances)" ]; then
        echo "Changes under deploy/fleet or instances/ are not on GitHub.  Push them first." >&2; exit 1
    fi
fi
COMMIT=$(git rev-parse --short HEAD)

OUT=$(mktemp -d)
trap 'rm -rf "$OUT"' EXIT

# A function that cannot be loaded takes the view down:  load it here first, with stand-ins for boto3.
mkdir -p "$OUT/stubs/botocore"
printf 'def client(*a, **k):\n    return None\n' > "$OUT/stubs/boto3.py"
: > "$OUT/stubs/botocore/__init__.py"
printf 'class ClientError(Exception):\n    pass\n' > "$OUT/stubs/botocore/exceptions.py"
(cd functions && PYTHONPATH="$OUT/stubs" python3 -c "import fleet; fleet.handler") \
    || { echo "functions/fleet.py does not load;  nothing was deployed" >&2; exit 1; }

# The list of instances, from the description files (each checked as instance.py checks it).
python3 - "$OUT/instances.json" <<'EOF'
import glob, json, os, sys
sys.path.insert(0, os.path.join('..', '..', 'tools'))
import instance
out = []
for path in sorted(glob.glob(os.path.join('..', '..', 'instances', '*.json'))):
    d = instance.load(path)
    out.append({'name': d['name'], 'title': d['title'], 'account': d['account'], 'region': d['region'],
                'stacks': instance.stacks_of(d)})
json.dump({'instances': out}, open(sys.argv[1], 'w'), indent=1)
print('instances:', ', '.join(d['name'] for d in out))
EOF

have() {
    aws cloudformation describe-stacks --stack-name "$STACK" --query "Stacks[0].Parameters[?ParameterKey=='$1'].ParameterValue" --output text 2>/dev/null || true
}
BUCKET=$(aws cloudformation describe-stacks --stack-name "$STACK" --query "Stacks[0].Outputs[?OutputKey=='FleetBucket'].OutputValue" --output text)
[ -n "$BUCKET" ] && [ "$BUCKET" != None ] || { echo "The fleet stack $STACK has no bucket:  make it first (see stack.yaml)." >&2; exit 1; }

aws cloudformation package --template-file stack.yaml --s3-bucket "$BUCKET" --s3-prefix deploy/fleet \
    --output-template-file "$OUT/packaged.yaml" >/dev/null

param() { local v; v=${!1:-}; [ -n "$v" ] && echo "$2=$v" || true; }
CALLBACK=$(have CallbackUrl); [ "$CALLBACK" = None ] && CALLBACK=''
deploy() {
    local over=($(param ADMIN_CIDR AdminCidr) $(param DOMAIN_NAME DomainName) $(param CERTIFICATE_ARN CertificateArn) ${CALLBACK:+CallbackUrl=$CALLBACK})
    aws cloudformation deploy --stack-name "$STACK" --template-file "$OUT/packaged.yaml" \
        --s3-bucket "$BUCKET" --s3-prefix deploy/fleet --capabilities CAPABILITY_IAM \
        --tags Project=archive-in-a-box aiab:instance=fleet \
        ${over[@]+--parameter-overrides "${over[@]}"} --no-fail-on-empty-changeset
}
deploy
NAME=$(aws cloudformation describe-stacks --stack-name "$STACK" --query "Stacks[0].Outputs[?OutputKey=='CloudFrontName'].OutputValue" --output text)
if [ -z "$CALLBACK" ] && [ -z "$(have DomainName | sed 's/None//')" ]; then
    CALLBACK="https://$NAME/"     # where sign-in returns, known only once the distribution exists
    deploy
fi

aws s3 cp ../fleet/site/ "s3://$BUCKET/site/" --recursive --quiet
echo "$COMMIT" | aws s3 cp - "s3://$BUCKET/site/commit.txt" --quiet
aws s3 cp "$OUT/instances.json" "s3://$BUCKET/instances.json" --quiet
aws cloudformation describe-stacks --stack-name "$STACK" --query "Stacks[0].Outputs[?OutputKey=='ViewUrl'].OutputValue" --output text
