# Soap4.me for Kodi

Kodi video add-on for TV shows and movies. Requires a Soap4.me account with an active subscription.

- Current release in `addon.xml` is **1.3.2** (Python 3, `xbmc.python` 3.0.1).
- Last Python 2 release was 1.0.20.

Configure your login and password in the add-on settings. The cache and session changes on this branch are unreleased. The first run uses the configured credentials to start a new session. Old unscoped cache files and unsent local positions are ignored.

## Documentation

- [API methods, sources and authentication errors](docs/api.md)
- [Cache and playback policy, request counts and manual Kodi checks](docs/api-cache.md)
- [Project priorities](docs/roadmap.md)
- [Development guidelines](AGENTS.md)

## Offline checks

Run from the repository root with Python 3. No Kodi installation or account is required.

```sh
python3 -m compileall -q addon.py resources tests
python3 -m unittest discover -s tests -v
git diff --check
```
