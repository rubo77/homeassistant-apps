# CHANGES

## 26-11-19 — local add-on repos + docker build support

- `ha-apps.py`: `LOCAL_REPO_DIR` (`HA_APPS_LOCAL_REPO`, default
  `$HA_APPS_DIR/local`) scanned as extra catalog source `local` — no git,
  plain `*/config.yaml` dirs. `find_addon` searches it too.
- `normalize()`: `build: true` or a `Dockerfile` next to `config.yaml`
  marks an add-on as locally built — image defaults to
  `ha-apps-local/<slug>:<version>`, no manifest/arch check.
- `cmd_install`/`cmd_update`: `build_dir` add-ons run
  `docker build --network host` instead of `docker pull`
  (--network host works around broken DNS on docker0 at nebelhaufen;
  runtime DNS via the internal resolver on ha_apps_net is unaffected).
- `build_run_args`: `devices:` list passed through as `--device`
  (needed for `/dev/snd` audio).
- `prefetch_sizes` skips locally built images (no registry manifest).
- `POST_INSTALL_NOTES["tidal"]`: PKCE login flow (Iris on 6680,
  login.tidal.com URL from logs, callback server on 8989), ALSA option,
  subscription requirement.
- Panel: `local` repo filter option + teal badge + tooltip
  (en/de + PANEL_I18N), customElements.define guard for double-eval,
  version 0.2.3.
- First local add-on: `tidal` (separate repo /var/www/tidal-addon) —
  Mopidy + mopidy-tidal + Iris + mopidy-mpd on debian:trixie-slim;
  mopidy pinned <4 (iris needs mopidy.models.serialize, removed in v4)
  and setuptools<81 (pkg_resources removed in v81). Verified on
  nebelhaufen: container up, Iris 200 on :6680, MPD OK on :6600,
  /dev/snd mapped, HDA Intel ALC262 present.
- 20.11.2026 installability gates: audio (no /dev/snd), bluetooth (no
  hci*), services `x:need` without an installed provider add-on
  (phpmyadmin -> mariadb); capability grants now actually wired into
  docker run args — docker.sock/dbus/udev mounts, --pid/--uts/--ipc
  host, --privileged (privileged/full_access), SYS_MODULE cap,
  usb/serial/devicetree/gpio/dri/snd device maps, NET_ADMIN for
  /dev/net/* add-ons

## 26-12-09 — tmpfs /tmp against stale bashio cache (file-explorer crash loop)

- Root cause of the ha_apps_file-explorer crash loop (53 restarts,
  1.4 GB json.log): bashio caches Supervisor API answers in
  `/tmp/.bashio` — including the container's own IP from
  `/addons/self/info`. Without a tmpfs that cache lives in the
  container's writable layer and survives `docker restart`. After a
  dockerd restart reassigned the container IP (.2 -> .4), every boot
  still rendered nginx ingress.conf with `listen 172.18.0.2` from the
  cache of the very first boot; the bind failed (address not
  available), s6 tore the container down, restart=unless-stopped
  looped it. Verified live: cache file dated first install, content
  the stale IP; fresh query to the stub returns the correct current
  IP. HAOS never hits this because the Supervisor assigns fixed
  per-add-on IPs — the cache stays valid there.
- Fix in `build_run_args`: `--tmpfs /tmp:rw,exec,mode=1777,size=256m`
  for every app container — the bashio cache now dies with each
  restart and all Supervisor data is re-queried fresh, independent of
  IP stability. Generic for all bashio/s6-overlay add-ons.
- Existing containers keep their poisoned cache until recreated —
  reinstall or update them through the store (data volumes are
  unaffected).
- Which add-ons this affects: every one built on the hassio base
  images (the whole official + community catalogs) ships bashio, and
  bashio caches in /tmp regardless. The crash symptom specifically
  hits add-ons whose nginx ingress binds their own container IP via
  bashio::app.ip_address — verified by GitHub code search in the
  community family, e.g. adguard-home, calibre-web, freshrss, grocy,
  homebox, influxdb, jellyfin, mealie, motioneye, mqtt-explorer,
  n8n, node-red, nzbget, qbittorrent, stirling-pdf, syncthing,
  tailscale, actual-budget, audiobookshelf (all use the same
  init-nginx + bashio::app.ip_address pattern; file-explorer was
  verified live here).

## 26-12-09 — live options editor + own-login post-install notes

- `ha-apps config <slug>`: reads options.json; with `--option key=value`
  merges values and restarts the container (add-ons only read options
  at boot). Shared `_coerce_value` bool/int coercion with install.
- Panel detail page of installed add-ons: editable live form generated
  from the config.yaml schema (bool -> checkbox, list(x|y) -> select,
  int/float/port -> number, password/str -> text), save posts only
  changed scalars to the new endpoint. Empty fields are left untouched
  (schema defaults apply).
- `GET/POST /api/ha_apps/addon/{slug}/options` (admin only) — POST
  validates keys and shells the scalars out to `ha-apps config`.
- post_install_notes: add-ons with a `password`-type schema field get
  a generated note that the app has its own login separate from the HA
  account, naming the default password and how to change it;
  file-explorer additionally documents the fixed 'admin' username.

## 26-12-09 — fresh post-install notes + high-port publishing

- post_install notes were snapshotted into installed.json at install
  time, so notes introduced later (the own-login hint) never appeared
  on already-installed apps. enrich() now recomputes them from the
  live catalog config on every scan; only the published port still
  comes from the metadata because it is only known at install time.
- The generic password note is skipped for slugs whose static
  POST_INSTALL_NOTES entry already documents credentials (file-explorer
  listed both). Panel note localization (en/de) with params; param
  substitution now replaces all occurrences (split/join), not one.
- file-explorer note now says where the password lives: the app resets
  it from the option on every boot, so it must be changed in the
  Options form on the detail page or with
  'ha-apps config file-explorer password=<new>' (stored in
  /var/lib/ha_apps/data/file-explorer/options.json) — changing it
  inside the FileBrowser UI does not survive a restart.
- publish_host_port(): privileged container ports (<1024) no longer
  publish as the same host port. A :80 publish is invisible in browser
  chrome (default port stripped — the link showed no port locally and
  a confusing truncated one through the remote proxy), privileged and
  collision-prone. They now map deterministically to 8000+port with
  the free-port scan resolving collisions (80 -> 8080, else 8081...).
  High container ports keep their number. Applies to fresh installs;
  existing containers keep their publish until reinstalled.

## 26-12-10 — volume map: local_apps/all_app_configs container paths

- file-explorer login failed with 401 even though the password hash in
  the database matched. Root cause chain: the add-on's boot-time user
  maintenance runs files.MakeUserDirs over the user's source scopes,
  which include /local_apps and /app_configs. VOLUME_MAP mounted those
  types at the wrong container paths (/addons and /addon_configs), so
  the dirs were missing, the update errored out before persisting, and
  the auth flow was left comparing against a plaintext password in
  memory (bcrypt "hashedPassword is not the hash of the given
  password"). HAOS mounts local_apps at /local_apps and
  all_app_configs at /app_configs — the map now matches.
- Debugging trap: filebrowser quantum does NOT take the login
  credentials in a JSON body. It reads the username from the URL query
  and the password from the url-encoded X-Password header, so testing
  with -d '{"username":...}' always yields 401 regardless of backend
  health. Correct probe:
  curl -X POST "http://host:8081/api/auth/login?username=admin" \
    -H "X-Password: <pw>"
- Recovery when the database has a broken user: stop the container,
  run the CLI in a throwaway container with the config copied out of
  the live one first (the init scripts generate it at boot, it is not
  in the image):
  docker cp <cname>:/etc/filebrowser/config.yaml /tmp/fb-config.yaml
  docker run --rm --entrypoint="" \
    -v /var/lib/ha_apps/data/file-explorer:/data \
    -v /tmp/fb-config.yaml:/etc/filebrowser/config.yaml:ro \
    ghcr.io/hassio-addons/file-explorer:0.1.0 \
    filebrowser set -u admin,<pw> -a -c /etc/filebrowser/config.yaml
  (note the comma syntax: -u username,password)

## 12.12.2026 — direct-UI publish rewrite + file-explorer verified

- scan never resolves webui_port from ingress_port anymore. Ingress
  answers 403 for everything here (nginx ACLs to the nonexistent HAOS
  supervisor IP), so the Web-UI button linked to a dead page. Order
  now: direct [PORT:x] template first; ingress-only add-ons fall back
  to the first declared container port — upstream leaves those null
  ("not required for Ingress"), but in this architecture the direct
  port is the ONLY working path.
- install publishes the direct UI port statically before first start
  via publish_host_port remap, travelling in extra_ports so
  meta.extra_publish reproduces it on update. The post-boot socket
  detection is now only the fallback for add-ons with no declared
  ports at all — it lost the race against slow s6-overlay boots
  (file-explorer ended up with ONLY 1337 published, no direct UI).
- build_run_args dedupes its legacy webui publish against extra_ports
  targets so update-time replay never double-publishes.
- file-explorer login verified end-to-end: admin/haappsdemo → 200 JWT
  on http://nebelhaufen:8081/. Tagged verified in SPECIAL_INSTALLERS.
- password note now shows the correct CLI syntax: `ha-apps config
  file-explorer --option password=<new>` — a bare positional
  `password=xy` is NOT accepted (argparse error, easy to miss in
  compound shell commands).
- open observation: file-explorer's options.json lost its password key
  between 10.12 and 12.12 (content was exactly upstream defaults).
  Neither CLI nor API merge-delete keys — suspect a remove+purge or
  manual intervention. Operational rule: after any reinstall check
  the password option.

## 15.12.2026 — file-explorer browser login fixed (nginx cookie domain)

- Root cause chain: filebrowser quantum never reads the JWT from the
  login response body — it expects the session cookie. The backend
  derives the cookie domain from the incoming Host/X-Forwarded-Host
  header. The upstream direct.gtpl nginx template defines its own
  `proxy_set_header X-Ingress-User ""` inside `location /`, and nginx
  drops ALL inherited proxy_set_header directives once a location sets
  its own — including `Host $http_host` from proxy_params.conf. So the
  backend saw Host=backend (the upstream name) and minted the cookie
  with `Domain=backend`, which every browser silently rejects for a
  page served as nebelhaufen:8081. UI login always failed while the
  API login (curl) returned 200 JWT.
- Fix is generic store machinery, not a container hack: new
  `mounts` list in SPECIAL_INSTALLERS mounts repo-shipped patch files
  over in-container paths (resolved relative to the ha-apps.py dir).
  `patches/file-explorer/direct.gtpl` re-adds the Host/X-Forwarded-*
  headers inside the location block; the s6 init renders it into
  direct.conf on every boot, so it survives restarts and recreates.
  deploy-ha-apps.sh rsyncs patches/ alongside ha-apps.py.
- Verified end-to-end: login POST → cookie without Domain=backend →
  /api/users?id=self returns 200 (was 401 before).
- Upstream bug in hassio-addons/app-file-explorer direct.gtpl still
  unfixed (checked 15.12.2026, version "dev"). If fixed upstream, the
  mount becomes a no-op-equivalent and can be dropped.

## 15.12.2026 (2) — upstream PR filed, patch aligned

- Filed https://github.com/hassio-addons/app-file-explorer/pull/22
  fixing the nginx header inheritance bug in both direct.gtpl and
  ingress.gtpl (the Ingress server had the same latent structure).
- Local patch aligned to the upstream fix shape: instead of re-adding
  single headers, proxy_params.conf is now included inside the
  location block. Difference that matters: the first local patch
  missed Accept-Encoding/Connection/Upgrade, which the event stream
  and websocket upgrade need. Re-verified end to end after restart:
  login 200 + /api/users?id=self 200 with cookie domain matching.
- Test trap: curl -b does not send a cookie whose Domain attribute
  does not match the connection host — testing via localhost with a
  forged Host header produces bogus 401s. Test against the real name.

## 15.12.2026 (3) — ingress emulation: apps embedded in the HA sidebar

The big one: add-on UIs now embed in the Home Assistant sidebar with
automatic login, exactly like on HA-OS. The stock frontend already
implements the whole client side (panel type "app", session bootstrap
via WS, ingress_session cookie) — what was missing is everything the
supervisor normally provides, now reimplemented in the integration:

- ingress.py: session store (in-memory, 15 min sliding TTL), the WS
  trio supervisor/ingress/session + validate_session + info, a minimal
  supervisor/api endpoint (/ingress/panels only), and the HTTP proxy
  view /api/hassio_ingress/<slug>/<path> adapted from core hassio
  ingress.py (streaming, websocket forwarding, header filtering).
- Sessions are bound to the HA user at creation; the proxy strips any
  inbound X-Remote-User-* and stamps them from the session, so add-ons
  auto-create/auto-login per HA user. Verified: filebrowser quantum
  signs in as the HA user, /api/users?id=self = 200 through ingress,
  no password prompt anywhere.
- THE central trick — source-IP spoofing instead of per-app patching:
  add-on nginx ACLs trust only 172.30.32.2 (the HAOS supervisor IP).
  The host carries it as a loopback alias (CLI ensures it at install,
  install.sh writes a systemd unit ha-apps-supervisor-ip.service for
  boot persistence) and the proxy binds outgoing connections to it
  (aiohttp TCPConnector local_addr) while connecting directly to the
  container IP — no NAT in the path, the stock ACL passes unmodified,
  works generically for every add-on that trusts the supervisor.
  Verified with curl: 403 without, 200 with the spoofed source.
- Panels reconcile on setup and after install/remove/update:
  frontend.async_register_built_in_panel("app", url=slug, icon from
  panel_icon, config={"addon": slug}). scan now passes through
  ingress/ingress_stream/panel_icon/panel_title.
- E2E verified via playwright through nest.z11.de: sidebar shows
  "File Explorer", clicking it embeds the app, user auto-logged-in,
  config tree browsable. Big-bundle load through the external chain
  needs ~12 s on first open — that is the proxy path, not a bug.
- PATH trap again: docker inspect inside the integration needs the
  _find_binary-style fallback, the HA systemd unit has a minimal PATH
  (first 502 cause).
- Security notes: the ingress view is requires_auth=False BY DESIGN —
  the random session cookie is the auth, exactly like the supervisor.
  Panels and session creation are admin-only for now (conservative;
  HAOS distinguishes per-addon panel_admin, not yet mapped).
