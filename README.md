# Soap4.me for Kodi

Kodi video add-on for TV shows and movies. Requires a Soap4.me account with an active subscription. Configure your login and password in the add-on settings.

- The manifest remains at **1.3.2** (Python 3, `xbmc.python` 3.0.1). The changes below are unreleased.
- The last Python 2 release was 1.0.20.

## Movie navigation

Open **Movies** and choose Latest, Popular, Favorites or All. The first row opens **Search, filters and sorting**. Use the Kodi keyboard for title fragments or several words. Combine genre or topic, franchise, year bounds, IMDb and Kinopoisk minimums, 4K and watch status. Set both year bounds to the same year for a single year.

Choose **Show movies** to apply, **Back** to cancel, or **Reset search, filters and sorting** to restore the section's default order. Title, year and rating sorts apply to the entire selection before paging. Each page contains up to 100 movies. The current directory URL retains the choices. Posters and ratings depend on available metadata and the Kodi skin.

## Family profiles

**Family profiles** is off by default in the add-on settings. Ordinary accounts can browse, play and save progress without calling `/family/`. If you use family profiles, enable this setting before browsing. Ordinary mode cannot detect profile changes on another device. If the first family check fails on an incompatible host, an ordinary account can turn the setting off again.

Where supported, **Profile** in the main menu shows the server selection. Stop playback, then choose an existing profile or **No profile**. The add-on verifies the change using the same account session. Turning off discovery cannot bypass known profiles or a pending check.

If a routine check times out, the last confirmed catalog in the same session remains available for local browsing only. If the result of a switch is unknown, reopen the add-on once connectivity returns. The server selection must be confirmed before access resumes.

Catalogs, local flags and positions now use separate storage for each account and profile. Previously unscoped data is ignored, including unsent positions. The first catalog load for each profile uses the network. The family endpoints are based on another client's observations and are **unverified on Kodi's API host**.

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
