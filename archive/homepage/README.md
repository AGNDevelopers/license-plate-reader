# Archived: landing page (homepage)

Archived 2026-11-25 at the user's request: the system now opens straight on the Reader (`/app`), and `/` redirects there.
This is the last version of the landing page (product intro, "Open Plate Reader" button, live preview on a sample photo,
How it works, Sources). It still uses `/assets/base.css` and the bundled fonts, which are kept in `web/`.

## To bring it back
1. Move the page back: `git mv archive/homepage/index.html web/index.html`
2. In `lpr_web.py`, `do_GET`: serve it again at `/` instead of redirecting, i.e. replace the redirect block with
   `return self.send_file(WEB / "index.html", "text/html; charset=utf-8")` for `url.path in ("/", "/index.html")`.
3. Optional: in `lpr_web.py` `main()`, open `url` instead of `url + "/app"` with `--open`; add a "Home" link back to the
   sidebar in `web/app.html` and `web/history.html` (`<a href="/" data-nav="home">`).

Or look at it without changing anything: `git show HEAD:archive/homepage/index.html`, or the commit before the
archive (`git log -- web/index.html`).
