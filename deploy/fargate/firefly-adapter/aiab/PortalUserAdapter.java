package aiab;

import edu.caltech.ipac.firefly.server.RequestAgent;
import edu.caltech.ipac.firefly.server.ServerContext;
import edu.caltech.ipac.firefly.server.network.HttpServiceInput;
import edu.caltech.ipac.firefly.server.security.AuthOpenidcMod;
import edu.caltech.ipac.firefly.server.security.SsoAdapter;
import edu.caltech.ipac.util.AppProperties;

import java.util.Arrays;

/**
 * Firefly's header adapter, also telling the services named in
 * sso.req.auth.hosts who the user is, and which groups they are in.
 *
 * The adapter it extends reads the user from X-Forwarded-User, which the
 * proxy in front writes, and passes it on as a bearer credential, but only
 * to a host equal to Firefly's own public one.  In this deployment the
 * services sit beside Firefly under another name (localhost), so they were
 * told nothing (seen on the live service, 11 December 2026).  Firefly's
 * own check already takes a list of further hosts;  this class hands it
 * the list, as Firefly's PersonalAccessToken adapter does.
 *
 * It also passes on, as X-Portal-Groups, the groups the proxy wrote in
 * X-Forwarded-Groups for a signed-in person, so that a private table is
 * theirs through Firefly as it is at the door (AUTH-DESIGN.md, phase 3).
 * The header goes with the credential, so Firefly's own cache of fetched
 * files, which is keyed by the headers sent, keeps one person's apart
 * from another's.
 *
 * Named to Firefly by the property sso.framework.adapter.
 */
public class PortalUserAdapter extends AuthOpenidcMod {

    // An empty entry would match every host (the check is "ends with").
    private static final String[] HOSTS =
            Arrays.stream(AppProperties.getProperty(SsoAdapter.REQ_AUTH_HOSTS, "").split(","))
                  .map(String::trim).filter(h -> !h.isEmpty()).toArray(String[]::new);

    private static final String GROUPS_IN = "x-forwarded-groups";
    private static final String GROUPS_OUT = "X-Portal-Groups";

    @Override
    public void setAuthCredential(HttpServiceInput inputs) {
        SsoAdapter.Token token = getAuthToken();
        if (token != null && token.getId() != null
                && SsoAdapter.requireAuthCredential(inputs.getRequestUrl(), HOSTS)) {
            inputs.setHeader("Authorization", "Bearer " + token.getId());
            String groups = groups();
            if (!groups.isEmpty()) {
                inputs.setHeader(GROUPS_OUT, groups);
            }
        }
    }

    private static String groups() {
        try {
            RequestAgent ra = ServerContext.getRequestOwner().getRequestAgent();
            String said = ra == null ? null : ra.getHeader(GROUPS_IN, "");
            return said == null ? "" : said.replaceAll("[^A-Za-z0-9_,-]", "");
        } catch (Exception e) {
            return "";
        }
    }
}
