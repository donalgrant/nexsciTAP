package aiab;

import jakarta.servlet.Filter;
import jakarta.servlet.FilterChain;
import jakarta.servlet.ServletException;
import jakarta.servlet.ServletRequest;
import jakarta.servlet.ServletResponse;
import jakarta.servlet.http.HttpServletResponse;
import jakarta.servlet.http.HttpServletResponseWrapper;

import java.io.IOException;

/**
 * Leaves out the length Firefly gives for its replies to the page (/CmdSrv), so that the server sends
 * them whole.
 *
 * Firefly 2026.4.1 gives the number of characters (ServCommand.java) and sends UTF-8, so each character
 * outside ASCII cuts a byte off the end and the page cannot read the JSON:  "Table Error:  Bad string"
 * from "Change HiPS", whose list holds "MIPS 24 µm" (Rachel Akeson, 16 December 2026).  With no length
 * given the server sends the reply in chunks, which need none.  When a release of Firefly counts bytes,
 * this can go.  Named to the server by META-INF/web-fragment.xml.
 */
public class ReplyLengthFilter implements Filter {

    @Override
    public void doFilter(ServletRequest request, ServletResponse response, FilterChain chain)
            throws IOException, ServletException {
        chain.doFilter(request, response instanceof HttpServletResponse http ? new NoLength(http) : response);
    }

    static class NoLength extends HttpServletResponseWrapper {
        NoLength(HttpServletResponse response) { super(response); }

        @Override
        public void setContentLength(int length) { }

        @Override
        public void setContentLengthLong(long length) { }
    }
}
