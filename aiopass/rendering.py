"""Template rendering with the page chrome: nav, version, flash + CSRF pages."""

from __future__ import annotations

import secrets

from fastapi import Request, Response
from fastapi.templating import Jinja2Templates

from .authz import Identity
from .config import Settings
from .flash import CSRF_COOKIE, FLASH_COOKIE, flash_context, open_flash
from .humanize import humanizers
from .i18n import I18n

_ICONS = {
    "home": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 9.5 12 3l9 6.5V20a1 1 0 0 1-1 1h-5v-6h-6v6H4a1 1 0 0 1-1-1z"/></svg>',
    "devices": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="4" width="20" height="13" rx="2"/><path d="M8 21h8M12 17v4"/></svg>',
    "activity": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 12h-4l-3 9L9 3l-3 9H2"/></svg>',
    "operator": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2 4 5.5v5c0 5.3 3.4 9.4 8 11 4.6-1.6 8-5.7 8-11v-5z"/></svg>',
    "profiles": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="9" cy="8" r="3.5"/><path d="M2.5 20c0-3.6 2.9-6 6.5-6s6.5 2.4 6.5 6"/><circle cx="17.5" cy="9" r="2.5"/><path d="M16 14.5c2.8.3 5.5 2.3 5.5 5.5"/></svg>',
}


def _item(path: str, title: str, href: str, icon: str) -> dict:
    return {
        "title": title,
        "href": href,
        "icon": _ICONS[icon],
        "active": path == href or (href != "/" and path.startswith(href)),
    }


def _nav_groups(path: str, is_owner: bool, gettext) -> list[dict]:
    """Sidebar sections: everyone's pages, then the operator's own group."""
    aiopass = [
        _item(path, gettext("Home"), "/", "home"),
        _item(path, gettext("Devices"), "/devices", "devices"),
        _item(path, gettext("Activity"), "/activity", "activity"),
    ]
    if is_owner:
        aiopass.append(_item(path, gettext("Operator"), "/operator", "operator"))
    groups = [{"label": "AIOPass", "links": aiopass}]
    if is_owner:
        groups.append({
            "label": gettext("Admin"),
            "links": [_item(path, gettext("Profiles"), "/profiles", "profiles")],
        })
    return groups


class Pages:
    """Everything the templates get without each route repeating it."""

    def __init__(
        self,
        templates: Jinja2Templates,
        settings: Settings,
        version: str,
        build_sha: str,
        build_date: str,
        i18n: I18n,
    ):
        self._templates = templates
        self._settings = settings
        self._version = version
        self._build_sha = build_sha
        self._build_date = build_date
        self._i18n = i18n
        # {% trans %} blocks resolve gettext/ngettext through the render
        # context, so each render uses its own locale; the variable
        # substitution happens in the compiled template (oldstyle).
        templates.env.add_extension("jinja2.ext.i18n")
        templates.env.install_null_translations()

    UI_LANG_COOKIE = "aiopass.ui_lang"

    def _locale(self, request: Request) -> str:
        """Per-user choice first (footer picker cookie), then
        AIOPASS_UI_LANG (auto = the browser's Accept-Language), English
        always the fallback."""
        cookie = request.cookies.get(self.UI_LANG_COOKIE)
        if cookie and cookie in self._i18n.available:
            return cookie
        return self._i18n.pick(
            request.headers.get("accept-language", ""), self._settings.ui_lang
        )

    def _lang_switch(self, locale: str) -> dict | None:
        """Footer picker data: the available locales, when there is a
        choice; hidden for a single-language install."""
        options = self._i18n.available
        if len(options) < 2:
            return None
        return {"current": locale, "options": options}

    def render(self, request: Request, name: str, status: int = 200, **context) -> Response:
        locale = self._locale(request)
        gettext = self._i18n.gettext(locale)
        ngettext = self._i18n.ngettext(locale)
        rel, rel_iso = humanizers(gettext, ngettext)
        context.setdefault("gettext", gettext)
        context.setdefault("ngettext", ngettext)
        context.setdefault("locale", locale)
        context.setdefault("rel", rel)
        context.setdefault("rel_iso", rel_iso)
        context.setdefault("logout_url", self._settings.logout_url)
        context.setdefault(
            "nav_groups",
            _nav_groups(request.url.path, bool(context.get("is_owner")), gettext),
        )
        context.setdefault("version", self._version)
        context.setdefault("build_sha", self._build_sha)
        context.setdefault("build_date", self._build_date)
        context.setdefault("lang_switch", self._lang_switch(locale))
        return self._templates.TemplateResponse(
            request=request, name=name, context=context, status_code=status
        )

    def error(
        self,
        request: Request,
        *,
        status: int,
        title: str,
        message: str,
        severity: str = "danger",
        **context,
    ) -> Response:
        # Titles/messages come from the routes as N_()-marked literals
        # (extractable); the catalog carries them and they translate
        # here. Extra context (e.g. the sidebar's config switcher)
        # flows through to the chrome.
        gettext = self._i18n.gettext(self._locale(request))
        return self.render(
            request, "error.html", status=status,
            title=gettext(title), message=gettext(message), severity=severity,
            **context,
        )

    def forbidden(self, request: Request) -> Response:
        return self.render(request, "forbidden.html", status=403)

    def page_with_flash(
        self, request: Request, identity: Identity, template: str,
        status: int = 200, **data,
    ) -> Response:
        """Render a page that may show a one-shot flash banner and needs a
        CSRF token (the landing form and the Profiles tab both do)."""
        flash_payload = open_flash(request, self._settings.csrf_secret)
        gettext = self._i18n.gettext(self._locale(request))
        flash_ctx = (
            flash_context(flash_payload, gettext) if flash_payload else None
        )
        token = request.cookies.get(CSRF_COOKIE) or secrets.token_urlsafe(32)
        response = self.render(
            request,
            template,
            user=identity.user,
            csrf=token,
            flash=flash_ctx,
            **data,
        )
        if request.cookies.get(CSRF_COOKIE) != token:
            response.set_cookie(
                CSRF_COOKIE,
                token,
                httponly=True,
                samesite="lax",
                secure=identity.proto == "https",
                path="/",
            )
        if flash_payload:
            response.delete_cookie(FLASH_COOKIE, path="/")
        return response
