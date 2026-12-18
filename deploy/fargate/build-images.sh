#!/bin/bash
# Build a release of Archive in a Box:  its three container images, pushed to ECR under the commit
# they were built from.  Nothing that an instance runs changes:  an instance runs the images its own
# tag names (at-<instance>, e.g. aiab-tap:at-pilot), and is moved to a release on purpose
# (INSTANCES-DESIGN.md;  tools/rebuild.sh, the panel's "run release").
#
# Runs inside the fleet's CodeBuild project (deploy/fleet/stack.yaml), from a directory that already
# holds this repository as ./nexsciTAP at the commit to build.  It needs Docker, the aws CLI and:
#
#   REGISTRY          <account>.dkr.ecr.<region>.amazonaws.com
#   IMAGE_PREFIX      repository name prefix (aiab -> aiab-tap, aiab-proxy, aiab-firefly)
#   SPATIAL_REPO, SPATIAL_REF   the spatial index library and the commit to build
#   FIREFLY_SOURCE    public Firefly image to serve (ipac/firefly:<version>)
#   RELEASE_BUCKET    optional:  where the release is recorded, releases/<commit>.json
#
# Every image is built before any is pushed, so a failure leaves nothing half there.
# (Until 18 December 2026 a build also moved the tag "live", which every task read, and restarted
# the one service:  with several instances, one instance's build would have changed the others'.)
set -euo pipefail

: "${REGISTRY:?}" "${IMAGE_PREFIX:?}" "${SPATIAL_REPO:?}" "${SPATIAL_REF:?}" "${FIREFLY_SOURCE:?}"

COMMIT="$(git -C nexsciTAP rev-parse --short HEAD)"
echo "Building nexsciTAP ${COMMIT} with SpatialIndex ${SPATIAL_REF}"

git clone --quiet "$SPATIAL_REPO" SpatialIndex
git -C SpatialIndex checkout --quiet "$SPATIAL_REF"

aws ecr get-login-password | docker login --username AWS --password-stdin "$REGISTRY" >/dev/null

TAP="$REGISTRY/$IMAGE_PREFIX-tap"
PROXY="$REGISTRY/$IMAGE_PREFIX-proxy"
FIREFLY="$REGISTRY/$IMAGE_PREFIX-firefly"

# A build's output is kept to itself unless it fails:  then its end is shown, which is where the reason is.
build() {
    docker build --progress=plain "$@" > build.log 2>&1 || { echo "THE BUILD FAILED:  docker build $*" >&2; tail -60 build.log >&2; return 1; }
}

# The TAP image's build context is the directory holding both source trees.
build -t "$TAP:$COMMIT" -f nexsciTAP/deploy/ec2/Dockerfile.tap .
build -t "$PROXY:$COMMIT" -f nexsciTAP/deploy/fargate/Dockerfile.proxy nexsciTAP/deploy/fargate

# Firefly as released; keep a copy of the requested version in ECR
# so that starting a task does not depend on Docker Hub.
FIREFLY_TAG="${FIREFLY_SOURCE##*:}"
if aws ecr describe-images --repository-name "$IMAGE_PREFIX-firefly" \
       --image-ids "imageTag=$FIREFLY_TAG" >/dev/null 2>&1; then
    echo "Firefly $FIREFLY_TAG is already in ECR"
else
    docker pull --quiet "$FIREFLY_SOURCE"
    docker tag "$FIREFLY_SOURCE" "$FIREFLY:$FIREFLY_TAG"
    docker push --quiet "$FIREFLY:$FIREFLY_TAG"
fi

# The same release with one class added, an adapter that tells the services
# beside Firefly who its user is (Dockerfile.firefly), tagged <version>-aiab-<commit>.
# (Built on the copy in ECR, so that a build does not depend on Docker Hub.)
build --build-arg "FIREFLY_SOURCE=$FIREFLY:$FIREFLY_TAG" \
    -t "$FIREFLY:$FIREFLY_TAG-aiab-$COMMIT" \
    -f nexsciTAP/deploy/fargate/Dockerfile.firefly nexsciTAP/deploy/fargate

# All three are built:  send them, under the commit's tags only.
for image in "$TAP:$COMMIT" "$PROXY:$COMMIT" "$FIREFLY:$FIREFLY_TAG-aiab-$COMMIT"; do
    docker push --quiet "$image"
done

# The release, recorded:  what it is made of, for the panels, the tools and the fleet view.
if [ -n "${RELEASE_BUCKET:-}" ]; then
    printf '{"release":"%s","built":"%s","firefly":"%s","spatialIndex":"%s","images":{"tap":"%s","proxy":"%s","firefly":"%s"}}\n' \
        "$COMMIT" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$FIREFLY_TAG" "$SPATIAL_REF" \
        "$IMAGE_PREFIX-tap:$COMMIT" "$IMAGE_PREFIX-proxy:$COMMIT" "$IMAGE_PREFIX-firefly:$FIREFLY_TAG-aiab-$COMMIT" \
        | aws s3 cp - "s3://$RELEASE_BUCKET/releases/$COMMIT.json" --content-type application/json --quiet
fi
echo "Release $COMMIT is built.  No instance runs it until it is moved there."
