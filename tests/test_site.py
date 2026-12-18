"""The service's own pages (deploy/fargate/site):  everything they point at is there, and the proxy serves them."""
import json
import os
import re
import subprocess

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
FARGATE = os.path.join(HERE, '..', 'deploy', 'fargate')
SITE = os.path.join(FARGATE, 'site')
PAGES = ['index.html', 'about/examples.html', 'account/index.html', 'account/back/index.html']
# Paths the proxy hands to Firefly or to TAP, not files of the site.
ELSEWHERE = ('/firefly/', '/TAP/')
# Firefly opens its TAP panel when asked this way (seen with Firefly 2026.4.1).
TAP_PANEL = '/firefly/?__action=layout.showDropDown&amp;view=TAPSearch'


def read(*path):
    with open(os.path.join(*path), encoding='utf-8') as f:
        return f.read()


def test_every_local_link_leads_somewhere():
    for page in PAGES:
        html = read(SITE, page)
        for target in re.findall(r'(?:href|src)="([^"]+)"', html):
            if target.startswith('#') or target.startswith(ELSEWHERE):
                continue
            assert target.startswith('/'), f'{page}: {target} is not written from the root'
            path, _, anchor = target.partition('#')
            path = 'index.html' if path == '/' else path.lstrip('/')
            if path.endswith('/'):
                path += 'index.html'        # the proxy serves a folder's index.html (try_files $uri/index.html)
            assert os.path.isfile(os.path.join(SITE, path)), f'{page}: {target} has no file'
            if anchor:
                assert f'id="{anchor}"' in read(SITE, path), f'{page}: {target} has no such place'


def test_anchors_within_a_page_exist():
    for page in PAGES:
        html = read(SITE, page)
        for anchor in re.findall(r'href="#([^"]+)"', html):
            assert f'id="{anchor}"' in html, f'{page}: #{anchor}'


def test_the_pages_name_no_host_but_the_one_the_script_replaces():
    """The address shown is filled in from where the page is served, so the pages hold only the default."""
    script = read(SITE, 'about', 'site.js')
    assert "location.origin + '/TAP'" in script
    for page in PAGES:
        hosts = set(re.findall(r'https?://([^/\s\'"<]+)', read(SITE, page)))
        assert hosts <= {'aiab.ipac.caltech.edu'}, hosts


def test_the_proxy_serves_the_pages():
    conf = read(FARGATE, 'nginx.conf.template')
    assert 'root /usr/share/nginx/aiab;' in conf
    assert 'location = / { try_files /index.html =404; }' in conf
    assert 'location /about/ { try_files $uri =404; }' in conf
    assert 'return 302 /firefly/' not in conf
    assert 'COPY site /usr/share/nginx/aiab' in read(FARGATE, 'Dockerfile.proxy')


def test_the_front_page_has_its_three_doors():
    html = read(SITE, 'index.html')
    for door in ('href="/firefly/"', f'href="{TAP_PANEL}"', 'href="#tap"'):
        assert door in html


def test_the_sources_are_well_formed():
    import json
    sources = json.loads(read(SITE, 'about', 'sources.json'))
    assert sources
    for table, src in sources.items():
        assert re.fullmatch(r'[a-z][a-z0-9_]*', table), table
        assert src['url'].startswith('https://') and ' ' not in src['url'], table
        assert src['from'].strip(), table
    assert "fetch('/about/sources.json')" in read(SITE, 'about', 'site.js')


def test_the_notice_reaches_every_page():
    """The administrator's notice: the service's pages include its script, and the proxy adds it to the portal's."""
    for page in ('index.html', 'about/examples.html'):
        assert '<script src="/about/banner.js"></script>' in read(SITE, page)
    conf = read(FARGATE, 'nginx.conf.template')
    assert 'sub_filter "</body>" "<script src=\\"/about/banner.js\\" defer></script></body>";' in conf
    script = read(SITE, 'about/banner.js')
    assert 'textContent = n.message' in script and 'innerHTML' not in script


def test_the_sky_image_is_pointed_at_a_copy_that_answers():
    """Firefly's default coverage image, by either name it has had, is rewritten to HIPS_URL."""
    conf = read(FARGATE, 'nginx.conf.template')
    assert 'sub_filter "http://alasky.u-strasbg.fr/DSS/DSSColor" "${HIPS_URL}";' in conf
    assert 'sub_filter "ivo://CDS/P/DSS2/color" "${HIPS_URL}";' in conf


def test_the_proxy_closes_what_the_public_has_no_use_for():
    """From the security review of 23 November 2026."""
    conf = read(FARGATE, 'nginx.conf.template')
    assert 'server_tokens off;' in conf
    assert 'location ^~ /firefly/admin { return 404; }' in conf
    for header in ('X-Content-Type-Options "nosniff"', 'X-Frame-Options "SAMEORIGIN"', '${HSTS_HEADER}'):
        assert header in conf
    # The redirect to the public name must not be kept by CloudFront.
    default = conf[conf.index('listen 80 default_server;'):conf.index('server_name ${PUBLIC_HOST}')]
    assert 'add_header Cache-Control "no-store" always;' in default and 'return 301' in default
    assert 'HSTS_HEADER' in read(FARGATE, 'stack.yaml') and 'HSTS_HEADER=""' in read(FARGATE, 'Dockerfile.proxy')


def test_the_proxy_tells_the_portal_who_its_viewer_is():
    """Firefly passes the name on to TAP, which takes it on trust:  the proxy must write it, always."""
    conf = read(FARGATE, 'nginx.conf.template')
    portal = conf[conf.index('location /firefly {'):conf.index('location /TAP {')]
    assert 'proxy_set_header X-Forwarded-User $portal_user;' in portal
    # A signed-in person's groups go to Firefly with them, and from nowhere else.
    assert 'proxy_set_header X-Forwarded-Groups $portal_groups;' in portal
    assert "map $door_user $portal_groups {\n    ''      '';\n    default $door_groups;\n}" in conf
    # The account where the door named one, and otherwise the viewer's address.
    assert re.search(r"map \$door_user \$portal_user \{\s+''\s+\$viewer_ip;\s+default \$door_user;", conf)
    # Firefly writes the browser's addresses from X-Forwarded-Host:  it must stay the public name,
    # so the proxy may only take away what a viewer sent, never write a name of its own.
    assert re.findall(r'proxy_set_header X-Forwarded-Host [^;]*;', portal) == ['proxy_set_header X-Forwarded-Host "";']
    # Nothing else of the proxy passes a viewer's own Authorization on as a name:  only a shared client's is read.
    stack = read(FARGATE, 'stack.yaml')
    assert '{Name: PROPS_sso__framework__adapter, Value: aiab.PortalUserAdapter}' in stack
    assert '{Name: PROPS_sso__req__auth__hosts, Value: localhost}' in stack
    adapter = read(FARGATE, 'firefly-adapter', 'aiab', 'PortalUserAdapter.java')
    assert 'package aiab;' in adapter and 'class PortalUserAdapter extends AuthOpenidcMod' in adapter
    # An empty host in the list would send the name everywhere:  Firefly's check is "ends with".
    assert 'filter(h -> !h.isEmpty())' in adapter
    # The groups go with the credential, as plain names.
    assert 'inputs.setHeader(GROUPS_OUT, groups)' in adapter and '"X-Portal-Groups"' in adapter
    assert 'Dockerfile.firefly' in read(FARGATE, 'build-images.sh')
    assert '{Name: SHARED_USER_LIMIT, Value: !Ref FireflyUserLimit}' in stack
    assert '{Name: SHARED_USER_ASYNC_LIMIT, Value: !Ref FireflyUserAsyncLimit}' in stack


def test_every_image_takes_its_base_packages_current_fixes():
    """Firefly's image had no such step, and its scan listed 113 high-graded findings (13 December 2026)."""
    firefly = read(FARGATE, 'Dockerfile.firefly')
    last = firefly[firefly.rindex('\nFROM firefly\n'):]
    assert re.search(r'USER root\n(?:#[^\n]*\n)*RUN .*?apt-get update .*?apt-get -y [^\n]*upgrade.*?\nUSER tomcat\n', last, re.S)
    # Firefly runs as the release's own user, not as root.
    assert last.rindex('USER tomcat') > last.rindex('USER root')
    assert 'RUN apk upgrade --no-cache' in read(FARGATE, 'Dockerfile.proxy')


def test_the_account_page_is_served_and_asks_the_tap_server():
    conf = read(FARGATE, 'nginx.conf.template')
    assert re.search(r'location /account/ \{.*?try_files \$uri \$uri/index\.html =404;\n    \}', conf, re.S)
    block = conf[conf.index('location = /account/api {'):]
    block = block[:block.index('\n    }')]
    assert 'limit_except POST' in block and 'proxy_pass http://127.0.0.1:8081;' in block
    assert 'add_header' not in block            # (it would drop the server's own headers)
    script = read(SITE, 'account', 'account.js')
    assert "'X-Account-Token': token()" in script and 'sessionStorage' in script and 'localStorage' not in script


def test_the_front_page_leads_to_the_account_page():
    """A person can find where to sign in from the front page:  the header and a section of its own."""
    page = read(SITE, 'index.html')
    assert page.count('href="/account/"') >= 2 and 'id="account"' in page


def test_the_proxy_believes_only_an_address_or_the_panel_as_the_viewer():
    """Insurance for a path to the service other than CloudFront:  no client may call itself the portal or "health"."""
    conf = read(FARGATE, 'nginx.conf.template')
    m = re.search(r'map "\$from_inside\|\$http_x_viewer_ip" \$viewer_ip \{(.*?)\n\}', conf, re.S)
    assert m and 'default                                                "unverified";' in m.group(1)
    rules = [(k.strip('"'), v) for k, v in re.findall(r'\n\s+("[^"]+")\s+("[^"]*"|\$\w+);', m.group(1))]
    def viewer(remote, said):
        for key, value in rules:
            hit = re.match(key[1:].replace('(?<', '(?P<'), f'{remote}|{said}')
            if hit:
                return hit.group('said') if value == '$said' else value.strip('"')
        return 'unverified'
    assert viewer('inside', '') == ''                      # Firefly's own requests:  the portal
    for said in ('panel', '131.215.9.9', 'health'):           # and whatever a request inside the task says of itself
        assert viewer('inside', said) == '', said
    assert viewer('outside', '131.215.9.9') == '131.215.9.9'
    assert viewer('outside', 'panel') == 'panel'
    for said in ('', 'health', '127.0.0.1x', 'firefly', 'a@b.edu', '1.2.3.4, 5.6.7.8'):
        assert viewer('outside', said) == 'unverified', said
    # Every route to the TAP server sends what the map made of it.
    assert conf.count('proxy_pass http://127.0.0.1:8081;') == conf.count('proxy_pass http://127.0.0.1:8081;\n        proxy_set_header X-Viewer-IP $viewer_ip;')
    # And what only the door may say goes on from the door's side alone, on every such route (13 December 2026).
    named = ('proxy_set_header X-Viewer-IP $viewer_ip;\n        proxy_set_header X-User $door_user;\n'
             '        proxy_set_header X-Groups $door_groups;\n        proxy_set_header X-Panel-Anonymous $door_anonymous;')
    assert conf.count(named) == conf.count('proxy_set_header X-Viewer-IP $viewer_ip;') >= conf.count('proxy_pass http://127.0.0.1:8081;')
    for name, header in (('door_user', 'http_x_user'), ('door_groups', 'http_x_groups'), ('door_anonymous', 'http_x_panel_anonymous')):
        assert f'map $from_inside ${name} {{\n    "outside"     ${header};\n    default       "";\n}}' in conf


def test_https_to_the_load_balancer_is_off_until_both_settings_are_given():
    """Item J:  the HTTPS listener and origin exist only with a name and a certificate;  without, the stack is as it was."""
    stack = read(FARGATE, 'stack.yaml')
    assert "HaveOriginTls: !And [!Not [!Equals [!Ref OriginDomainName, '']], !Not [!Equals [!Ref OriginCertificateArn, '']]]" in stack
    for name in ('LoadBalancerTlsSecurityGroup:', 'TlsListener:', 'TlsListenerRule:'):
        i = stack.index('  ' + name)
        assert 'Condition: HaveOriginTls' in stack[i:i + 200], name
    assert 'OriginProtocolPolicy: !If [HaveOriginTls, https-only, http-only]' in stack
    assert 'DomainName: !If [HaveOriginTls, !Ref OriginDomainName, !GetAtt LoadBalancer.DNSName]' in stack
    # The HTTPS rule demands the same secret header as the plain one.
    tls = stack[stack.index('  TlsListenerRule:'):stack.index('  # The control panel (deploy/panel) puts')]
    assert 'HttpHeaderName: X-Origin-Secret' in tls and 'forward' in tls


def test_firefly_never_takes_its_host_from_the_viewer():
    # Security review of 12 December 2026:  Firefly sends its user's credential to its own host.
    conf = open(os.path.join(FARGATE, 'nginx.conf.template')).read()
    block = conf[conf.index('location /firefly {'):]
    block = block[:block.index('\n    }')]
    for header in ('X-Forwarded-Host', 'X-Forwarded-Port', 'Forwarded'):
        assert f'proxy_set_header {header} "";' in block


def test_whom_the_portal_asks_for_passes_only_from_inside_the_task():
    # Security review of 12 December 2026:  the TAP server believes a bearer name and X-Portal-Groups from the portal.
    conf = open(os.path.join(FARGATE, 'nginx.conf.template')).read()
    assert re.search(r'map \$from_inside \$inside_authorization \{\s+"inside"\s+\$http_authorization;\s+default\s+"";', conf)
    assert re.search(r'map \$from_inside \$inside_portal_groups \{\s+"inside"\s+\$http_x_portal_groups;\s+default\s+"";', conf)
    blocks = conf.split('location ')
    to_tap = [b for b in blocks if 'proxy_pass http://127.0.0.1:8081;' in b]
    assert len(to_tap) >= 8
    for b in to_tap:
        assert 'proxy_set_header Authorization $inside_authorization;' in b, b[:40]
        assert 'proxy_set_header X-Portal-Groups $inside_portal_groups;' in b, b[:40]


def test_the_account_page_keeps_its_sign_in_in_memory_and_runs_only_its_own_script():
    # Security review of 12 December 2026:  any script of this host, Firefly's among them, can read the browser's storage.
    js = open(os.path.join(SITE, 'account', 'account.js')).read()
    assert 'setItem(KEY' not in js and 'getItem(KEY' not in js and 'localStorage' not in js
    assert "let held = '';" in js and 'held = t.access_token;' in js
    conf = open(os.path.join(FARGATE, 'nginx.conf.template')).read()
    block = conf[conf.index('    location /account/ {'):]
    block = block[:block.index('\n    }')]
    csp = re.search(r'add_header Content-Security-Policy "([^"]+)" always;', block).group(1)
    # The pool's sign-in host and region are the task's settings, filled in at start;  the image's own by
    # default (INSTANCES-DESIGN.md).
    docker = open(os.path.join(FARGATE, 'Dockerfile.proxy')).read()
    for name in ('SIGNIN_HOST', 'COGNITO_REGION'):
        csp = csp.replace('${%s}' % name, re.search(name + r'=(\S+)', docker).group(1))
    rules = dict((r.split()[0], r.split()[1:]) for r in csp.split('; '))
    assert rules['script-src'] == ["'self'"] and rules['frame-ancestors'] == ["'none'"] and rules['default-src'] == ["'none'"]
    host = json.load(open(os.path.join(SITE, 'account', 'config.json')))['host']
    assert 'https://' + host in rules['connect-src'] and 'https://cognito-idp.us-west-2.amazonaws.com' in rules['connect-src']
    for header in ('X-Frame-Options "DENY"', 'X-Content-Type-Options "nosniff"', 'Referrer-Policy "no-referrer"', 'Cache-Control "no-store"'):
        assert f'add_header {header} always;' in block
    assert '${HSTS_HEADER}' in block                     # a location's own headers replace the server's:  it is repeated
    # The page has no script of its own written into it.
    html = open(os.path.join(SITE, 'account', 'index.html')).read()
    assert not re.search(r'<script(?![^>]*\ssrc=)[^>]*>', html) and not re.search(r'\son[a-z]+\s*=', html)


def test_only_the_proxy_can_reach_the_tap_server():
    # Security review of 12 December 2026, item 4:  a secret per task, in a volume Firefly does not mount.
    conf = open(os.path.join(FARGATE, 'nginx.conf.template')).read()
    to_tap = [b for b in conf.split('location ') if 'proxy_pass http://127.0.0.1:8081;' in b]
    assert len(to_tap) >= 8
    for b in to_tap:
        assert 'proxy_set_header X-Proxy-Secret $tap_secret;' in b, b[:40]
    stack = read(FARGATE, 'stack.yaml')
    firefly = stack[stack.index('        - Name: firefly'):stack.index('        - Name: proxy')]
    assert 'handshake' not in firefly and 'MountPoints' not in firefly
    proxy = stack[stack.index('        - Name: proxy'):stack.index('  Service:')]
    assert '{SourceVolume: handshake, ContainerPath: /handshake, ReadOnly: true}' in proxy
    assert proxy.count('PROXY_SECRET_FILE') == 1
    tap = stack[stack.index('        - Name: tap'):stack.index('        - Name: firefly')]
    assert '{Name: PROXY_SECRET_FILE, Value: /handshake/proxy-secret}' in tap
    assert "('X-Proxy-Secret', open('/handshake/proxy-secret').read().strip())" in tap
    docker = read(FARGATE, 'Dockerfile.proxy')
    assert 'COPY proxy-secret.sh /docker-entrypoint.d/' in docker


def test_the_proxy_takes_the_secret_or_none(tmp_path):
    script = os.path.join(FARGATE, 'proxy-secret.sh')
    run = lambda env: subprocess.run(['sh', script], env=dict(os.environ, NGINX_CONF_D=str(tmp_path), **env),
                                     capture_output=True, text=True)
    out = tmp_path / '00-tap-secret.conf'
    assert run({}).returncode == 0
    assert out.read_text() == 'map $host $tap_secret { default ""; }\n'
    secret = tmp_path / 'secret'
    secret.write_text('abc_DEF-123"; evil\n')
    assert run({'PROXY_SECRET_FILE': str(secret)}).returncode == 0
    assert out.read_text() == 'map $host $tap_secret { default "abc_DEF-123evil"; }\n'
    assert run({'PROXY_SECRET_FILE': str(tmp_path / 'none')}).returncode != 0


def _account_host(tmp_path, **env):
    script = os.path.join(FARGATE, 'account-host.sh')
    r = subprocess.run(['sh', script], env=dict(os.environ, NGINX_CONF_D=str(tmp_path), **env), capture_output=True, text=True)
    out = tmp_path / '00-account-host.conf'
    return r.returncode, out.read_text() if out.exists() else ''


def test_without_an_account_host_nothing_changes(tmp_path):
    code, conf = _account_host(tmp_path, ACCOUNT_HOST='', PUBLIC_HOST='svc.example.org')
    assert code == 0 and conf == 'map $host $account_host { default ""; }\n'


def test_the_account_page_is_served_on_its_own_host_only(tmp_path):
    # Security review of 12 December 2026, item 2.
    host = json.load(open(os.path.join(SITE, 'account', 'config.json')))['host']
    code, conf = _account_host(tmp_path, ACCOUNT_HOST='acct.example.org";evil', PUBLIC_HOST='svc.example.org',
                               PUBLIC_SCHEME='https', HSTS_HEADER='add_header Strict-Transport-Security "max-age=1" always;',
                               SIGNIN_HOST=host)
    assert code == 0
    assert conf.startswith('map $host $account_host { default "acct.example.orgevil"; }')
    assert 'server_name acct.example.orgevil;' in conf
    csp = re.search(r'add_header Content-Security-Policy "([^"]+)" always;', conf).group(1)
    rules = dict((r.split()[0], r.split()[1:]) for r in csp.split('; '))
    assert rules['script-src'] == ["'self'"] and rules['frame-ancestors'] == ["'none'"]
    assert 'https://svc.example.org' in rules['connect-src']
    host = json.load(open(os.path.join(SITE, 'account', 'config.json')))['host']
    assert 'https://' + host in rules['connect-src']
    # The page, its API, the style and the notice;  everything else goes to the service's host.
    assert 'location = /account/api {' in conf and 'location /about/ {' in conf
    assert 'location = /account/session { return 404; }' in conf
    assert 'return 301 https://svc.example.org$request_uri;' in conf
    assert conf.count('proxy_set_header X-Proxy-Secret $tap_secret;') == 3        # (the API, the notice, the brand)
    assert 'proxy_set_header Authorization "";' in conf and '$http_authorization' not in conf
    assert conf.count('Strict-Transport-Security') == 2
    assert _account_host(tmp_path, ACCOUNT_HOST='acct.example.org', PUBLIC_HOST='')[0] != 0


def test_the_service_host_sends_the_account_page_away_but_keeps_the_session():
    conf = read(FARGATE, 'nginx.conf.template')
    api = conf[conf.index('    location = /account/api {'):]
    assert api.split('\n')[1].strip().startswith('if ($account_host) { return 404; }')
    page = conf[conf.index('    location /account/ {'):]
    assert 'if ($account_host) { return 301 ${PUBLIC_SCHEME}://$account_host$request_uri; }' in page.split('\n')[1]
    session = conf[conf.index('    location = /account/session {'):]
    session = session[:session.index('\n    }')]
    assert 'limit_except POST { deny all; }' in session and 'proxy_pass http://127.0.0.1:8081;' in session
    assert 'location /account/back/ {' in conf
    docker = read(FARGATE, 'Dockerfile.proxy')
    assert 'COPY account-host.sh /docker-entrypoint.d/31-aiab-account-host.sh' in docker
    assert 'nginx -t' in docker
    stack = read(FARGATE, 'stack.yaml')
    assert stack.count("{Name: ACCOUNT_HOST, Value: !If [HaveAccountName, !Ref AccountDomainName, '']}") == 2
    assert '[!Ref DomainName, !Ref AccountDomainName]' in stack
    people = read(FARGATE, '..', 'people', 'stack.yaml')
    assert people.count('!Sub https://${AccountName}/account/') == 2
    js = read(SITE, 'account', 'account.js')
    assert "location.hostname === CONFIG.account" in js and "action: 'handoff'" in js and "credentials: 'include'" in js
    back = read(SITE, 'account', 'back', 'back.js')
    assert "!asked.startsWith('/account')" in back and "credentials: 'same-origin'" in back


_REPO = __import__('pathlib').Path(__file__).resolve().parent.parent

def test_the_account_page_shows_no_words_from_its_address():
    # Security review of 12 December 2026, item 5:  error_description is anyone's text.
    js = (_REPO / 'deploy' / 'fargate' / 'site' / 'account' / 'account.js').read_text()
    assert 'error_description' not in js.replace("text of\n      // their choosing in error_description", '')


def test_the_command_line_sign_in_is_off_unless_asked_for():
    text = (_REPO / 'deploy' / 'people' / 'stack.yaml').read_text()
    assert "CommandLineSignIn:\n    Type: String\n    Default: 'off'" in text
    assert text.count('ALLOW_ADMIN_USER_PASSWORD_AUTH') == 1 and '- CommandLine' in text


def test_the_door_holds_only_a_hash_of_the_panels_secret():
    text = (_REPO / 'deploy' / 'fargate' / 'stack.yaml').read_text()
    assert '${PanelSecret}' not in text and "var panel = '${PanelSecretHash}'" in text


def test_the_second_factor_is_a_setting_of_the_pool_and_the_page_knows_it():
    # David Imel, 15 December 2026:  required of every account before outside access.
    text = (_REPO / 'deploy' / 'people' / 'stack.yaml').read_text()
    assert "MfaConfiguration: !If [Required, 'ON', OPTIONAL]" in text and 'Required: !Equals [!Ref SecondFactor, required]' in text
    assert json.load(open(os.path.join(SITE, 'account', 'config.json')))['secondFactor'] == 'required'
    js = read(SITE, 'account', 'account.js')
    mfa = js[js.index('<div id="mfa">'):]
    need = mfa[mfa.index('${required()'):mfa.index(': state.mfa')]
    # Where it is required there is no button to stop:  Cognito would take the request and go on asking.
    assert 'id="mfaoff"' not in need and 'id="mfaon"' in need


def test_the_authenticators_key_is_shown_as_a_qr_code_made_in_the_page():
    # David Imel, 16 December 2026:  typing the key by hand was tedious.
    js = read(SITE, 'account', 'account.js')
    assert 'window.QR.svg(uri, 240)' in js and '${esc(SecretCode)}' in js        # the key is still there to type
    html = read(SITE, 'account', 'index.html')
    assert html.index('/account/qr.js') < html.index('/account/account.js')
    qr = read(SITE, 'account', 'qr.js')
    # What the code holds is a secret:  nothing in its maker can send it anywhere or keep it.
    assert not re.search(r'fetch\(|XMLHttpRequest|sendBeacon|Storage|document\.|https?://(?!www\.w3\.org/2000/svg)', qr)


def test_the_qr_codes_are_the_ones_a_reader_read():
    # Each pattern's fingerprint, taken when codes of versions 1 to 15 from this same code had been read
    # back whole by a QR reader that is not ours (Apple's CIDetector, 22 of 22, 16 December 2026).
    import shutil
    if not shutil.which('node'):
        pytest.skip('needs Node')
    key = ('otpauth://totp/Archive%20in%20a%20Box%3Aperson%40example.edu?secret='
           'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567ABCDEFGHIJKLMNOPQRST&issuer=Archive%20in%20a%20Box')
    script = ("const Q=require(process.argv[1]),c=require('crypto');let long=false;try{Q.modules('x'.repeat(413))}catch(e){long=true}"
              "console.log(JSON.stringify([long,...['x',process.argv[2],'y'.repeat(412)].map(t=>{const m=Q.modules(t);"
              "return [m.length,c.createHash('sha256').update(m.map(r=>r.map(Number).join('')).join('/')).digest('hex').slice(0,16)]})]))")
    out = subprocess.run(['node', '-e', script, os.path.abspath(os.path.join(SITE, 'account', 'qr.js')), key],
                         capture_output=True, text=True, check=True, timeout=30).stdout
    assert json.loads(out) == [True, [21, 'd17fbaa4c91d6671'], [49, '106c9870aab5e3e7'], [77, 'eaf50c72d5ef4f8a']]


def test_the_front_page_searches_every_catalog_at_once():
    page, js = read(SITE, 'index.html'), read(SITE, 'about', 'find.js')
    assert '<script src="/about/find.js"></script>' in page and 'id="find"' in page and 'id="found"' in page
    assert "fetch('/TAP/search-all?TARGET='" in js
    # What the service or the address says is written as text:  a name is anyone's words.
    for way in ('innerHTML', 'outerHTML', 'insertAdjacentHTML', 'document.write', 'eval('):
        assert way not in js, way
    # The radii offered are all within what the service takes.
    from TAP import everywhere
    form = page[page.index('id="find"'):page.index('id="found"')]
    for value in re.findall(r'<option value="([^"]+)"', form):
        everywhere.radius_of(value)


def test_the_filter_for_fireflys_replies_is_built_in_and_named():
    """Firefly gives a reply's length in characters and sends bytes:  "Bad string" for any "µ" (16 December 2026)."""
    import xml.etree.ElementTree as ET
    docker = read(FARGATE, 'Dockerfile.firefly')
    assert 'src/aiab/*.java' in docker and '-C src META-INF/web-fragment.xml' in docker and 'lib/servlet-api.jar' in docker
    ns = {'j': 'https://jakarta.ee/xml/ns/jakartaee'}
    tree = ET.fromstring(read(FARGATE, 'firefly-adapter', 'META-INF', 'web-fragment.xml'))
    assert tree.find('j:filter/j:filter-class', ns).text == 'aiab.ReplyLengthFilter'
    assert tree.find('j:filter/j:async-supported', ns).text == 'true'
    # Only the replies to the page:  a file it downloads keeps its length.
    assert [e.text for e in tree.findall('j:filter-mapping/j:url-pattern', ns)] == ['/CmdSrv/*', '/sticky/CmdSrv']
    code = read(FARGATE, 'firefly-adapter', 'aiab', 'ReplyLengthFilter.java')
    assert 'public void setContentLength(int length) { }' in code and 'public void setContentLengthLong(long length) { }' in code


def test_fireflys_options_are_json_and_say_what_they_should():
    import json
    stack = read(FARGATE, 'stack.yaml')
    said = json.loads(re.search(r"PROPS_FIREFLY_OPTIONS\n\s+Value: !Sub '(.*)'", stack).group(1).replace('${ServiceTitle}', 'X'))
    assert said['tap']['additional']['services'][0]['label'] == 'X' and said['SIAv2']['additional']['services'][0]['label'] == 'X'
    assert said['tap']['additional']['services'][0]['value'] == 'http://localhost/TAP' and said['tap']['defaultMaxrec'] == 500000
    assert said['SIAv2']['additional']['services'][0]['value'] == 'http://localhost/sia'
    mocs = said['hips']['adhocMocSource']['sources']
    # Our own tables' maps, in the place Firefly has for another archive's list.
    assert said['hips']['adhocMocIncludeAdditionSources'] == 'irsa,lsst' and "PROPS_lsst__moc__masterUrl, Value: 'http://localhost/TAP/coverage/mocs.csv'" in stack
    assert mocs[0] == 'ivo://CDS/P/allWISE/color' and len(mocs) == len(set(mocs)) == 34 and all(re.fullmatch(r'ivo://[^,\s]+', m) for m in mocs)


def test_the_account_pages_settings_are_the_instances_own(tmp_path):
    """account-config.sh writes config.json from the task's settings (INSTANCES-DESIGN.md);  without a
    pool it leaves the image's own, and it keeps only plain characters."""
    script = os.path.join(FARGATE, 'account-config.sh')
    (tmp_path / 'account').mkdir()
    (tmp_path / 'account' / 'config.json').write_text('{"pool": "image"}')
    run = lambda **env: subprocess.run(['sh', script], env=dict(os.environ, SITE_ROOT=str(tmp_path), **env),
                                       capture_output=True, text=True)
    assert run(ACCOUNT_POOL='').returncode == 0
    assert json.loads((tmp_path / 'account' / 'config.json').read_text()) == {'pool': 'image'}
    r = run(ACCOUNT_POOL='us-west-2_ABC"};x', ACCOUNT_CLIENT='abc123', SIGNIN_HOST='demo-people.auth.example.com',
            PUBLIC_HOST='demo.aiab.example.org', ACCOUNT_HOST='demo-account.aiab.example.org')
    assert r.returncode == 0, r.stderr
    got = json.loads((tmp_path / 'account' / 'config.json').read_text())
    assert got == {'pool': 'us-west-2_ABCx', 'client': 'abc123', 'host': 'demo-people.auth.example.com',
                   'service': 'demo.aiab.example.org', 'account': 'demo-account.aiab.example.org', 'secondFactor': 'required'}
