# Changelog

All notable changes to docker-updater are documented here.

## [2.7.6] — 2026-12-30

### Changed
- On the System tab, an update's output now appears at the top of the machine's card, so a long package list no longer hides it.
- Compact rows on a phone are one line each: the Local and project chips are left off there (another machine's name still shows), and a long container name is cut short.

### Fixed
- **Windows machines no longer miss updates.** Driver updates and optional cumulative updates now appear in the System tab; before, a machine could show as up to date while Windows Settings offered one. Optional drivers are still left out. **Copy `contrib/dock-winstatus.ps1` to your Windows machines again** to get this.

## [2.7.5] — 2026-12-30

### Changed
- On a phone, a compact row's "Update Available" label is now a **What's new?** button that opens the changelog, which compact rows had no room for. A deferred row's label opens it too.
- Recent Updates no longer shows a failed update once a later update of that container has succeeded, so it does not look like a second successful one.

## [2.7.4] — 2026-12-27

### Changed
- **Drawn status marks instead of emoji.** The ticks for "All up to date", Recent Updates, the System tab and success messages (and the warning and failed marks in Recent Updates) now look the same on every device and follow the theme. Machine cards on the System tab show a tick when up to date.
- The "All up to date" box takes about half the height.

## [2.7.3] — 2026-12-26

### Fixed
- **An update no longer starts a container on new, empty anonymous volumes.** Data in a volume Docker named itself (from an image's `VOLUME` line, `-v /path`, or a Compose volume with no name) was left behind when the container was recreated, and for a Compose service a rollback did not bring it back either. The same volumes are now mounted again. As with `docker compose up`, a volume is kept even if a newer image ships different files at that path.
- If an earlier update left you with an empty app: the old data is probably still on disk in an unused volume. **Do not run `docker volume prune`** until you have checked `docker volume ls -f dangling=true`.

## [2.7.2] — 2026-12-25

### Fixed
- **Updating a container no longer breaks the ones that share its network.** A service with `network_mode: "service:x"` (or the same for `pid` or `ipc`) points at the ID of the container it joins, so it lost its network when that one was recreated, and could not start after a reboot. Such containers are now recreated against the new one, or restarted when a restart is enough, after an update, a rollback or a failed update. One that cannot be handled safely (for example its image tag has moved) is left alone, with a warning in the log saying what to run.

## [2.7.1] — 2026-12-25

### Fixed
- A failed router update stayed on the card, and kept a waiting router blocked, after the router had been repaired. It now clears when a later check finds nothing left to install and everything that worked before the update works again. **Copy `contrib/dock-owrt` to your routers again** to get this.
- Retrying a failed update now still tests for everything that worked before the first attempt.

## [2.7.0] — 2026-12-25

### Added
- **Update an OpenWrt router from the System tab** (opt-in per router). Install the helper `contrib/dock-owrt` on a router and it gets **Update all** and **Reboot**: it backs up its settings first, refuses anything that would remove packages or change the kernel, and afterwards tests that internet, DNS, ad blocking, mesh and Wi-Fi still work. A router can be set to update only after another has passed. Routers without the helper stay read-only.

## [2.6.0] — 2026-12-23

### Changed
- **New look, in the style of Windows 11.** The menu is now down the left side (along the bottom on a phone). Updates, Deferred, Up to Date, Unchecked and All are filters on one **Containers** page. The six themes remain; Dark and Light have new colours.
- **The check button says what it checks** ("Check Containers" or "Check System"), and is no longer shown on Backups, Hosts or Settings.

### Added
- **Search** on the container lists.
- **Comfortable or compact rows**, remembered for each list in your browser.
- **Summary cards** (updates ready, hosts online, backups kept) above the list on wider screens, with a switch in Settings to hide them. The System tab has one for each machine, showing whether it has updates; a click opens its details. The machine cards also show on phones, two across, and can be folded away.

### Fixed
- A machine added while a System check was running was not checked until the next one.
- A Windows machine waiting for a restart now says why in plain words instead of "Component servicing".

## [2.5.1] — 2026-12-18

### Security
- **Release notes in "What's new" could run script in the dashboard.** The notes come from whoever publishes an image, and a link in them could carry quote characters that broke out of the link's address and added an event handler (for example run on hover). Quotes are now escaped, so a note can no longer add anything to a link. Exploiting it needed an image author's release notes, an update pending for that image, and you opening "What's new" and hovering the link. Reported privately by Ugur Celik (ucsurf).

## [2.5.0] — 2026-12-18

### Added
- **OpenWrt firmware notices.** A router card now says when a newer OpenWrt release exists: a newer version of the series it runs (25.12.6 → 25.12.7), or a newer stable series (24.10.8 → 25.12). It is a notice and a notification only; firmware is never downloaded or installed from here. The router reports its release in the check it already runs, and the app compares it with OpenWrt's public release list (one small request at most every 6 hours, nothing about the router is sent). Nothing changes on the router, so the key line you already added keeps working. Snapshot builds are not compared.

## [2.4.0] — 2026-12-18

### Added
- **OpenWrt routers** can be added to the System tab, as a read-only machine type like Synology and Windows: pick **OpenWrt router (read-only)** when adding a machine. It lists the packages `apk upgrade` would change on the router, with the installed and the new version, and you install them on the router itself. Nothing is ever installed or restarted from here. Like the rest of System updates it is off by default: nothing of it appears unless you switch System updates on in Settings and add a router. Nothing is installed on the router: setup is one line in its SSH key file, which locks the key to a single fixed read-only check (it only simulates `apk upgrade`). See "Setting up an OpenWrt router" in the README. Needs OpenWrt 25.12 or later (apk).

### Fixed
- If a Linux machine's own automatic updates install a package before you press **Update** on it, the log now says the package is already up to date and there is nothing to do, and the list is refreshed. It used to show a red "failed (exit status 2)" for something that was not a failure.

## [2.3.1] — 2026-12-15

### Fixed
- A container started with `--rm` is no longer stopped by an update or rollback. Docker deletes such a container as soon as it stops, so updating one removed it with nothing to restore. It still shows in the update list, with a note to recreate it yourself.
- If a container disappears during an update, the log now says so and names the image it was running, instead of pointing to a `_old` container that doesn't exist.
- An interrupted-operation record for a container that no longer exists is cleared, so it no longer blocks later updates.
- Add-host and add-machine fields have accessible labels. Some badge and button text has stronger contrast in the Light and Nord themes.

## [2.3.0] — 2026-12-13

### Before you upgrade
- Let any running update or rollback finish first. Startup recovery now acts only on operations that 2.3.0 recorded itself.
- Don't restart Docker or the host while docker-updater is updating itself. If that happens and it doesn't come back, rename `docker-updater_old` to `docker-updater`, set its restart policy again and start it.
- A backup made by an earlier version may need **Backups → Review backup** before you can roll it back. Compose backup copies on the local host are recognised automatically. On remote hosts, review them to get the Rollback button back.
- A `{name}_old` container that docker-updater can't verify is no longer removed automatically, and it blocks updates to that service. Review it in Backups, or check it in Docker and remove it yourself.

### Fixed
- **Backups → Review recovery** lets you retry local recovery or accept a running replacement after checking its ID. Recovery handles lost Docker create responses using an operation label.
- Self-updates use a temporary watcher to recover from helper exits and can leave an unverified legacy backup untouched.
- Compose rollback copies omit Compose labels. An occupied temporary name no longer blocks creation of a separate copy.
- Backups remain visible for stopped services. Remote scans preserve backup confirmations made during the scan.
- Updates now prepare settings before stopping the service and attempt recovery if stopping or renaming fails. A verified previous backup survives a failed update.
- Startup recovery checks the recorded operation and container ID. Restarting the updater no longer replaces a deliberately stopped service with a retained backup.
- Backup cleanup and rollback verify ownership. Use **Review backup** to confirm an older container’s Docker ID before enabling rollback and cleanup.
- Failed replacements that Docker cannot remove can be moved aside to restore service. Unresolved local operations keep their recovery records across restarts.
- Rollbacks now respect the configured backup retention window on local and remote hosts.
- Reload, Back and Forward restore the dashboard tab. Disabled optional tabs fall back to Updates.
- Tab counts and grey badges have stronger contrast. The DSM notice uses singular and plural wording and expands to show package names with a click, tap or keyboard.

### Changed
- Rolling back a Compose service is now refused, leaving it running, if a Compose-safe copy of the current container can't be prepared.
- The Docker image publishing workflow now requires the automated tests and JavaScript syntax check to pass.

## [2.2.6] — 2026-12-13

### Fixed
- **The page said nothing when it could not reach Docker.** It now shows a banner saying what cannot be reached and how old the information on screen is, until the connection is back.
- **Opening the dashboard on another device could erase your language.** A browser set to Auto cleared the language chosen by hand elsewhere, which push notifications use. Picking Auto yourself still clears it.
- **Half the tabs were off screen on a phone.** They now wrap onto more rows.
- **Some buttons failed silently.** Check Now, Defer, Un-defer, host Test and Add, and removing a machine now say when a request fails.
- **Most pop-ups ignored the keyboard.** They now close with Escape, keep Tab inside and return you to where you were.

## [2.2.5] — 2026-12-11

### Fixed
- **Updating Docker left docker-updater cut off until you restarted it.** The update replaces the Docker socket, and the container kept the old one, so the page showed errors or sat on "Updating…". docker-updater now notices, waits for any running job to finish, and exits so Docker starts it again, usually within two minutes. It only does this when its container has a restart policy (`unless-stopped`, `always` or `on-failure`).

## [2.2.4] — 2026-12-11

### Fixed
- **A German sentence counted the wrong thing.** When no unused image could be removed, it read as if the number counted backups or containers; it counts images. Thanks @m0nn3.

## [2.2.3] — 2026-12-11

### Fixed
- **Long container names ran into the image name in Recent Updates on a phone.** On narrow screens the image now sits under the name, and the age under running/stopped.

## [2.2.2] — 2026-12-11

### Changed
- **The two log buttons now say which is which.** On a container card, **Log** is now **Update log** (what happened when the container was updated or rolled back), and **Logs** is now **Container logs** (what the container itself is printing). The Recent Updates list keeps its short **Log** button.

## [2.2.1] — 2026-12-08

### Fixed
- **The "Held back" note could be wrong.** It said such an update usually unlocks by itself, which is not true for one that needs new packages, as a new kernel does. Each held-back package now says why: it needs new packages (and how to install it), it was put on hold on the machine, or it is most likely a staged rollout.
- **"None of these updates should need a reboot" could appear above cards marked "May need reboot".** The line now takes held-back packages into account.

### Upgrading
- To see the reason, install the new `contrib/dock-sysupdate` on each Linux machine: `sudo install -m 755 dock-sysupdate /usr/local/sbin/dock-sysupdate`, then press **Check System Now**. With the old script everything else still works.

## [2.2.0] — 2026-12-01

### Added
- **German translation.** The dashboard and push notifications are now available in German. Pick **Deutsch** under **Settings → Appearance → Language**; on **Auto**, a browser set to German gets it automatically. Translated and contributed by @m0nn3 (#42). Thank you!

## [2.1.4] — 2026-12-01

### Fixed
- **The System tab's update output could stop short of the end.** The page stopped reading the output as soon as the run was over, so its last lines, including **✔ finished** or the failure message, were sometimes never shown and the update looked stuck. It now reads the output once more after a run ends, also for an update so quick that it finished before the first read.

## [2.1.3] — 2026-11-27

### Fixed
- **Updating a deferred container left it deferred.** After **Update Now** it stayed under **Deferred** until the deferral ran out, and its newer updates were not announced in the meantime. A successful update now removes the deferral, on every host. A failed update keeps it. If a container is already stuck this way, press **Undefer** once.

## [2.1.2] — 2026-11-27

### Fixed
- **An updated container showed as "Not Checked" until the next check.** On the local host, updating a container threw its check result away, so it moved to **Unchecked** straight after a successful update. It is now marked **Up to date**, on every host.
- **A container could vanish from a remote host.** If the registry lookup returned nothing, for example for an image built on that machine, the container appeared on no tab. It is now listed under **Unchecked**.
- **A rolled-back container on a remote host still said "Up to date".** It now shows as unchecked, with the reason, until the next check.

### Changed
- **Unchecked says why.** Containers pinned to an exact image digest (`image@sha256:…`) are labelled **Pinned**, and no registry lookup is made for them. Others say whether the image was not found in the registry (built locally, or private), the registry's rate limit was reached, the lookup failed, the local image could not be read, or the container was rolled back. Run **Check Now** once after upgrading to fill the reasons in.

## [2.1.1] — 2026-11-25

### Fixed
- **The dashboard could stop updating itself and look stuck.** If the server answered the status request with an error, for example for a moment while Docker was restarting, the page never asked again, so a running update appeared frozen until you reloaded. It now keeps retrying.

### Added
- **A warning before updating Docker from the System tab.** Updating `docker-ce`, `containerd.io` or similar restarts Docker, which leaves docker-updater holding a Docker connection that no longer exists until its own container is restarted. The package row and the confirmation now say so, and name the command (`docker restart docker-updater`). docker-updater works out whether it runs on that machine by comparing hostnames, so the warning is definite there and not shown for your other machines; if it can't tell, it warns cautiously.
- **A reason shown under a held-back package.** "Held back by apt" now says why in plain view: most often Ubuntu is rolling the update out in stages and it unlocks by itself within a few days.
- **A Beta badge on the System updates setting**, since the feature is new and still being refined.

## [2.1.0] — 2026-11-25

### Added
- **Groundwork for a German translation.** The language list now has a third entry, `de`, with an empty block in `static/i18n_messages.json`. Nothing changes for you yet: a language is only offered in Settings, and followed from a German browser, once its block has strings, and any string it is missing is shown in English. A translator can now add the German block without touching any code. New tests check that a German block uses only existing keys and keeps every `{placeholder}`. Thanks @m0nn3 for offering to translate and maintain it.

## [2.0.2] — 2026-11-24

### Fixed
- **A MAC address set on a network (`mac_address:` under the network in a Compose file, or `--mac-address`) was lost when docker-updater recreated the container (#41)** — the replacement came back with a new, Docker-generated MAC, which breaks anything keyed on the old one such as a DHCP reservation. The MAC address, and any per-network driver options, are now carried over in a normal update, in the self-update path and on rollback. MACs that Docker simply derives from the container's IP address are left alone. Tested on a real container with a fixed MAC on two networks, through an update and a rollback. Thanks @mayberryjp

## [2.0.1] — 2026-11-24

### Fixed
- **A healthcheck set in your Compose file (or with `docker run --health-*`) was lost when docker-updater recreated the container (#40)** — the recreated container fell back to its image's own healthcheck, so for an image without one (such as `redis:alpine`) it ended up with none. A later `docker compose up` then failed with "dependency failed to start: container has no healthcheck configured" for anything using `condition: service_healthy`. The healthcheck is now carried over, in a normal update, in the self-update path and in the rollback backup copy. A healthcheck that is simply the image's own is left alone, so a newer image can still change it. Tested on a real Compose container on Docker 29 / Compose 5.8. Thanks @m0nn3

## [2.0.0] — 2026-11-24

A major release: for the first time docker-updater also looks at the **machines themselves**, not only the containers on them. I added it because I run four machines on my home network, on different operating systems — one of them a headless Ubuntu server — and wanted an easy way to see what system updates were waiting. Everything new is **off by default and invisible until you switch it on** — nothing is checked or stored and the dashboard has no System tab.

### Added
- **Optional System updates tab** — **Settings → Also check system (OS package) updates on my machines**, or `CHECK_SYSTEM_UPDATES=true` for the initial default (a choice saved in Settings wins). Lists the package updates waiting on the Linux machines you add (Debian/Ubuntu, apt): each package with its installed and offered version, a **Security** badge, a **May need reboot** hint and a **Held back** badge for anything apt will not install from here. **What's changed** shows the changelog first; **Update** per package or **Update all** streams the apt output live and **Hide** puts it away afterwards; a **Reboot required** banner names the reason and **Reboot…** asks first and is off while an update runs. Before you update, a line says whether the pending packages are likely to need a reboot (a guess from kernel and core-library names; the machine's own answer is the banner afterwards). One push notification per machine when a new set of updates appears or a reboot becomes pending. Several machines can be added. Each machine is reached over SSH with a key locked (`restrict,command=…`) to `contrib/dock-sysupdate`, a script that accepts exactly five commands, validates package names against a strict pattern and the machine's current upgradable list, and uses no shell. See README, "System updates".
- **Synology NAS support, read-only** — add a NAS as **Synology (DSM, read-only)**. It lists a pending DSM update and the packages that are out of date, and you install them in DSM as usual; there is no Update, Reboot or changelog button for it, and the server refuses those requests too. A small script (`contrib/dock-dsmstatus`) runs as root from DSM's Task Scheduler, asks DSM three read-only questions through its own API (is a new DSM available, which packages are installed, the newest version on offer for each) and writes the answers to one file; docker-updater reads that file over an SSH key locked to printing it. Packages are compared the way Package Center does it: **only stable releases count** (a beta is ignored unless you opt in to the beta channel in DSM), and **both** Synology's own catalogue and any third-party sources you added (SynoCommunity, for example) are asked — DSM returns those as two separate lists, and using either alone silently drops the other's packages. A package found in no source cannot be checked, and the card says how many there are rather than calling them up to date. The card warns when the NAS's file is more than 12 hours old (the scheduled task has stopped). Tested on DSM 7.3.2 only. See README, "Setting up a Synology NAS".
- **Windows PC support, read-only** — add a PC as **Windows (read-only)**. It lists the software updates Windows Update has waiting (title and KB number, a **Security** badge, a **May need reboot** hint) and a **Reboot required** banner when a restart is pending, and you install them in Windows Update as usual; there is no Update, Reboot or changelog button for it, and the server refuses those requests too. Two small PowerShell scripts do the work: `contrib/dock-winstatus.ps1` runs as SYSTEM from a scheduled task, **only searches** Windows Update (it never downloads, installs, hides or restarts anything) and writes one file, and `contrib/dock-winstatus-ssh.ps1` is the only thing docker-updater's SSH key may run — `status` prints the file, `refresh` starts the scheduled task, waits for it and then prints the file, and anything else is treated as `status`. Microsoft Defender definition updates are left out by default because they arrive several times a day and install themselves. Needs OpenSSH Server on the PC. See README, "Setting up a Windows PC".

### Changed
- **The System check is independent of the container check.** It starts at the beginning of a check in its own thread with its own lock, so a slow or unreachable machine (an `apt-get update` can take minutes) never holds up the container scan, its banner or its notification. With the System option on, the top-right button is **Check Docker Now** on every tab except System, where it is **Check System Now**, and each tab shows only its own "Checking…" banner. `POST /api/check` now checks containers only; the scheduled and start-up checks still do both. With the option off the button is the plain **Check Now** it always was.
- The update output of a System run no longer comes back after a page reload unless a run is in progress.
- **Machine cards can be folded away.** Click a machine's name to fold it down to one line — its name, a summary ("3 updates", red when any is a security update; "Up to date"; "Offline"; "Reboot required") and the time of its last check; a Linux machine keeps its **Update all** button. Which cards are folded is remembered per machine in your browser.
- README: the Homepage note now says the community widget supports `API_KEY` (it was "in development"); it is still not part of Homepage itself.
- **Check System Now refreshes Windows machines on demand**, as it already did for Linux: it runs the PC's scheduled task, waits for it (usually 20 to 60 seconds) and reads the fresh answer, instead of re-reading a file up to 6 hours old. A Synology still re-reads the file its own scheduled task wrote.

### Security
- With **no login** configured the System tab shows a warning, because anyone who can open the page could then update and reboot the machines. If only you can reach the dashboard (a login proxy such as Cloudflare Access in front, or a network only you use) the warning can be hidden with one click; that is remembered in your browser only. The login covers every System endpoint, the read-only API key covers none of them and does **not** see the machine list in `/api/status`, and while the option is off every System endpoint answers 404 and nothing can be added, run or rebooted.
- The keys for a Synology and for a Windows PC can each do almost nothing: the Synology key can only print one file, and the Windows key can only print one file or start one fixed scheduled task that only searches Windows Update. Whatever the connection sends is never run or used as a path, and both are limited to the docker-updater host with `from=`.
- Machine addresses must start with a letter or digit on both sides of the `@` and are passed to ssh after `--`, so an address can never be read as an ssh option (`-oProxyCommand=…`); a hand-edited machine list is checked the same way. Package names reported by a machine are filtered to well-formed Debian names, and names in the page are escaped for use inside the buttons. Updates never remove an installed package (`--no-remove`).

## [1.18.2] — 2026-11-24

### Fixed
- **A container managed by Docker Compose could be left stopped after the next `docker compose up -d` (#39)** — the backup kept for rollback was the old container renamed to `<name>_old`, and it still carried its `com.docker.compose.*` labels. Compose finds a service's containers by label, so it saw two copies of the service; while recreating the live one it removed the backup and left the live container in the **Created** state, never started. Reproduced and fixed on Docker 29 / Compose 5.8. For a Compose-managed container the backup is now a stopped copy **without** the Compose labels, made before the new image is pulled and swapped in once the update has worked (the self-update path too). `docker compose up` then leaves it alone, and it no longer deletes your rollback point. Thanks @m0nn3
  - **One thing changes on rollback:** the container you roll back to is that copy, so Compose does not recognise it afterwards (its labels cannot be put back). `docker compose up` reports that the name is in use; the rollback log explains the way back (pin the previous image in your compose file, `docker rm -f` the container, `docker compose up -d`). Its networks, aliases and fixed addresses are restored on rollback.
  - Falls back to the previous behaviour (renaming the original) when a copy can't be made, e.g. if the image tag had already moved on before the update started.
- **Rollback was refused on hosts using Docker's containerd image store** (the default for new Docker 29 installs): "The backup's image is no longer present". Once an image's tag moves on, that store no longer lets you look the old image up, although the backup container is intact and starts fine. The check is now relaxed only on that store; if the backup really cannot start, the current container is put straight back, as before. Hosts using the classic store keep the strict check.

## [1.18.1] — 2026-11-18

### Changed
- **Containers whose image has no registry digest now show up in Unchecked** — offline imports (`docker save` / `docker load`) and local builds used to be hidden from the dashboard altogether, so there was no way to tell they weren't being watched. They are now listed under **Unchecked** by default with the reason "Built locally or imported, no registry digest" (English and Chinese), with no registry lookup and no Update button, so nothing can be overwritten. The opt-in setting from 1.18.0 still decides whether they are actually checked; turning it off puts them back in Unchecked even if an earlier check had found an update or they were deferred, and if a lookup fails with it on they stay in Unchecked instead of disappearing. Remote hosts keep the entries in their cached scan, so no extra connections are made. Contributed by @mayberryjp (#37, #38)

## [1.18.0] — 2026-11-18

### Added
- **Optional check of images that have no registry digest** (imported offline or built locally) — **Settings → Also check images with no registry digest**, or `CHECK_IMAGES_WITHOUT_DIGEST=true` for the initial default (a choice saved in Settings wins). An image moved with `docker save` / `docker load` keeps its tag but loses its `RepoDigests`, so it looked exactly like a local build and was skipped, which meant it could never show as an update. With the option on, such an image is compared with the registry by image ID (nothing is pulled). **Off by default, and with it off nothing changes:** local builds are skipped as before, in the scan, the dashboard and the Images tab, and results cached while it was on are hidden again. A local build that shares a name with a public image can be flagged as an update when it is on, and Update would replace it with the registry image, so the setting says so. Contributed by @mayberryjp (#36)

## [1.17.2] — 2026-11-17

### Security
- **`paramiko` updated 3.4.0 → 5.0.0** (CVE-2026-44405, low: SHA-1 for RSA signatures). docker-updater never used it for a connection: `ssh://` hosts are opened through the system `ssh` program (`use_ssh_client=True`), and `paramiko` is installed only because Docker's Python library imports it before it will accept an `ssh://` host. Updated anyway so image scanners report nothing. Checked end to end against a real SSH host before release.

## [1.17.1] — 2026-11-17

### Security
- **Dependencies updated for published advisories** (GitHub Dependabot): `requests` 2.31.0 → 2.33.0 (CVE-2024-35195, CVE-2024-47081, CVE-2026-25645), `flask` 3.0.3 → 3.1.3 (CVE-2026-27205), `apprise` 1.9.3 → 1.11.0 (CVE-2026-59180). None was a practical risk in how docker-updater uses them (it never disables certificate checks, has no `.netrc`, and doesn't use the affected zip helper), but they are patched now. `paramiko` followed in 1.17.2. No behaviour changes.

## [1.17.0] — 2026-11-02

### Added
- **Optional read-only `API_KEY`** — a dashboard or widget can now read `GET /api/status` with `Authorization: Bearer <key>` instead of holding the admin password, which can also start updates and rollbacks. The key works for that one endpoint only (not other endpoints, not other methods, and it creates no session), is ignored unless login is enabled, must be at least 16 characters, and changes nothing when unset. Suggested by @sabbath88, whose [Homepage widget](https://github.com/gethomepage/homepage/discussions/7305) counts containers from this endpoint (#33)

## [1.16.4] — 2026-11-01

### Fixed
- **Reclaiming images was easy to lose track of, and it offered images that could not be removed** — the list offered every untagged image, so "select all" on a host with rollback backups tried to delete images a backup still needed and Docker refused. The list now marks an image held by a container, saying which backup keeps it and until when (or that a running or stopped container uses it), greys it out so it cannot be selected, and counts it separately ("4 can be removed now · 8 held"); "select all" covers only what can really go. Once the backup expires or is deleted in the Backups tab, its image becomes removable.
- **Leaving the Settings page blanked the list and lost the result** — the panel is rebuilt every time Settings is opened, and a finished job was discarded the first time it was read, so coming back mid-job showed nothing. The list is now restored, and the job is remembered on the server: while it runs the page shows its progress with a note that leaving is safe, and a finished job's result (what was freed, what was skipped and why) stays until you dismiss it or an hour passes, even across a page reload. A second reclaim on the same host while one is running is refused and the page shows the running one instead.
- **A big image was reported as failed when Docker was only slow** — removal used Docker's default 60-second request limit, so a multi-GB image on a slow disk was shown as skipped with a cryptic `UnixHTTPConnectionPool` message although Docker went on to delete it. Removal now waits up to 15 minutes per request; if a request still times out, the image is checked again and counted as removed if it has gone, and otherwise reported as "Docker was still removing it — check again shortly". Skip reasons are translated (English and Chinese)

## [1.16.3] — 2026-10-23

### Fixed
- **Updating a container silently dropped settings it was started with** (reported on issue #32, where an `nvidia` image crash-looped after an update and was rolled back) — the replacement container was built from a short list of fields, so everything else vanished: GPU reservations (`--gpus`, `runtime: nvidia`), memory and CPU limits, ulimits, shm size, log options, sysctls, `init`, a read-only root filesystem, group-add and more. The new container now starts with every setting the old one had, taken straight from what Docker reported, apart from the few docker-updater sets itself (mounts, ports, network and restart policy). Terminal and stdin flags (`tty`, `stdin_open`) and the stop signal and timeout are carried over too. Applies to normal updates and to docker-updater's own self-update. Checked on a real Docker host: a throwaway container with a memory limit, shm size, ulimit, log options, sysctl, init, read-only root, tty and a custom stop signal lost all of them across an update before this change and none after. A healthcheck defined only on the container (not in the image) is still not carried over

## [1.16.2] — 2026-10-22

### Fixed
- **Telegram ran the hosts of a multi-host notification together** (reported on issue #31) — v1.16.1 separated each host's block with a blank line, but Telegram, through apprise, squeezes empty lines out, so `Local:` and the next host's heading sat straight under the previous list. The gap is now a line holding a no-break space, which Telegram keeps; other services show it as an ordinary blank line. Single-host notifications are unchanged

## [1.16.1] — 2026-10-22

### Changed
- **Update notifications list one name per line** (suggested on issue #31) — the message used to run every name together separated by commas, which got crowded once a few updates, or a few long image names, arrived at once. Each update now has its own line, in alphabetical order. With updates on more than one host, each host's names sit under a `Host:` heading with a blank line between hosts. The "(N deferred, not shown)" and "(N already notified, still pending)" notes still follow the list. Applies to all notifications, not only unused images

## [1.16.0] — 2026-10-21

### Added
- **Check images that no running container uses** (opt-in, issue #31) — until now only running containers were looked at, so an image sitting on the host (a database you haven't started in months, a tool you keep around) could be many versions behind with nothing to say so. Switch on **Settings → Also check images that no container is using** (or `CHECK_UNRUNNING_IMAGES=true` for the initial default; a saved choice wins) and each tagged image that no running container uses is compared with its registry. **Informational only: nothing is ever pulled.** The new **Images** tab lists each image and, when a newer version exists, shows the `docker pull` command for you to run — there is deliberately no button, because an old image may belong to something with data and a newer version can refuse the data the old one wrote. **Off by default, and with no trace while off**: nothing is scanned or stored, the status data carries no `unused_images` key at all, and the tab doesn't exist in the page (apart from the switch itself); switching it off deletes what was stored. Untagged images (what every update leaves behind) and locally built ones are skipped; an image a running container is using is left to the normal check, matched by image ID *and* by the reference the container was created from, so a daemon that reports IDs differently can't make a running container's own image show up as unused. Updates are added to the scheduled notification marked "(unused image)" and follow *Only notify about new updates*; remote hosts are scanned too. On a real host with 70 images it took about 70 seconds to check 32 unused ones. English and Chinese

## [1.15.19] — 2026-10-19

### Changed
- **Calmer, more useful unpacking display on the update card.** While an image unpacks, the card's bar was a stripe sliding across and snapping back to the start every 1.5 seconds — and with two updates running, two of them, out of step, for minutes. Distracting, and it said nothing about progress. Now the card reads `Unpacking the image · 3 of 8 layers done` with a bar filled to that fraction. It is purple rather than the download's blue so the switch reads as a second stage, not the download running backwards, and the bar is rebuilt on the change instead of animating from full to empty. A big image can spend most of its time on one layer, so the count may sit still near the end — honest, and quiet. The remaining "waiting" states (starting, finishing, a single-layer image, an older server) no longer slide: a slow fade in place, and static if you have asked your system for reduced motion. The fade's phase is pinned to the clock, because while anything updates the page re-fetches status every 2 seconds and rebuilds every card, and a rebuilt element restarts its animation — which is also why the old stripe seemed to keep jumping back to the start. Found by logging the bar's element id once a second during a real update. English and Chinese

### Added
- **`layers_done` and `layers_total` on each pull in `GET /api/pulls`** — how many of the layers Docker has announced so far are fully unpacked (layers already on the host count as done). Unpacking has no byte count of its own, so this is the only real progress available once the download ends. `layers_total` can grow while the download is still under way, so it is only meaningful when `phase` is `extracting`. Existing fields are unchanged

## [1.15.18] — 2026-10-19

### Added
- **Only notify about new updates** (Settings, off by default) — until now every scheduled check sent a notification listing *every* pending update, so one you hadn't got around to applying was repeated daily (#30). With the option on, each update is announced once. The notification lists only the new ones and adds a line saying how many earlier ones are still pending, so a shorter message doesn't look like updates went missing. "New" is decided by the registry digest, not the container name: a newer release of something you've been ignoring alerts again, and so does an update that returns after you applied the previous one. Deferral still works as before (a deferred update is held back and announced once when the deferral expires). Records are kept per container and per host in `data/state.json`, are written even while the option is off (so turning it on doesn't re-announce what's already known), and an offline host's records survive its outage. If a notification fails to send, nothing is recorded and the next check tries again — `send_notification` now reports whether the message actually went out. English and Chinese

## [1.15.17] — 2026-10-17

### Added
- **Live download status on the update card** — while a container updates, its card now says what it's doing instead of just spinning: `Downloading 62% · 247MB of 380MB` (with a `~` on the total while it's still an estimate), then `Unpacking the image — this can take a few minutes for large ones`, then `Replacing the container…` once the download ends and the old container is being swapped out. Until now the card gave no sign of progress, so an image that spent minutes unpacking — Open WebUI, with five updates sharing the disk — looked hung. It reads the progress API added in 1.15.14–1.15.16 (`/api/pulls`), polled once a second only while something is updating, and updates the card in place rather than redrawing the list. The bar is a real percentage while the size is known and an animated stripe while unpacking (static if you've asked your system for reduced motion). English and Chinese

## [1.15.16] — 2026-10-17

### Added
- **`phase` on each pull in `GET /api/pulls`** — `starting`, `downloading`, `extracting` or `finishing`. The byte counts stop at 100% when the download ends, but unpacking a large image can take far longer than downloading it (53s after a 13s download on the NAS; minutes for Open WebUI with five pulls sharing the disk), and an entry lives until the pull stream ends. So a progress display showed "100%" for minutes and looked stuck. `extracting` means nothing is left to download but layers are still being unpacked; `downloading` stays in force while any layer is queued or in flight, since Docker unpacks early layers while later ones are still arriving; `finishing` means every layer is done, or the image was already current. Worked out from Docker's own per-layer events; the existing fields are unchanged, and nothing in the dashboard uses it yet

## [1.15.15] — 2026-10-17

### Fixed
- **A pull that downloads nothing no longer shows a stale estimate** — v1.15.14 starts a pull's progress from the update check's saved download size. When several containers share an image (four here use `nginx:alpine`), the first one to update leaves its layers on the host, so the others' saved estimate is out of date: they showed `0.0MB / 25.0MB, 0%` for a couple of seconds, then vanished, for a pull that downloaded nothing. Docker sends no per-layer events for an already-current image, so nothing ever replaced the estimate. Now, if the registry digest the check saw is already among the local image's `RepoDigests`, the pull is a no-op and no estimate is given (the entry stays `null`, which is the truth: unknown). If that lookup fails, the estimate is kept rather than guessed away. Found the same afternoon by updating `homarr-weather` and then `gmail-triage` while watching `/api/pulls`

## [1.15.14] — 2026-10-17

### Added
- **Image pull progress API** — `GET /api/pulls` lists the image downloads currently running (container, image, host, downloaded bytes, total, percent), including remote-host updates and self-updates. It uses the same session authentication as the rest of the API, and an entry disappears when its pull finishes, fails or is cancelled. Nothing in the dashboard shows it yet — it's there for scripts and for a progress bar later. Contributed by @mayberryjp (#29)

### Changed
- **Download progress now has a percentage from the first second.** Docker downloads a few layers at a time, and a layer only reports its size once it starts, so the stream alone can't give a total until the last layer begins — on a real 8-layer, 398MB pull that was the first 57% of the transfer, during which `total_bytes` and `percent_complete` were `null` before jumping straight to 62%. The update check has already worked out the compressed download size from the registry, so that figure is now used as the total until Docker's own is complete. A new `total_estimated` field says which kind of number you're looking at, and while it's `true` the percentage never exceeds 99, so an estimate can't claim the download is finished. On the tested pull the estimate matched the stream's final total to the byte (398,351,173). With no estimate — the container hasn't been checked yet — behaviour is unchanged

## [1.15.13] — 2026-10-03

### Added
- **The Rollback dialog now says what a rollback won't revert** — rollback swaps the container back to the previous image and configuration, but data in its volumes and bind mounts stays exactly as the newer version left it. For an app that migrates its database on first start, that can leave the previous version unable to start at all — which is what happened rolling Homarr back from v2 to v1: the container came back, then crash-looped on a database v2 had already converted. The dialog now lists the container's writable mounts and warns that they won't be restored. Read-only mounts, tmpfs and the Docker socket are left out, since none of them can carry a migration. If the mounts can't be read, it warns anyway rather than let the rollback look complete

### Documentation
- New **Rollback restores the container, not its data** section under Backup & rollback, plus a Caveat: back up the data of apps that migrate before updating them, and restore it if a rolled-back app won't start. docker-updater doesn't snapshot data itself — copying a live database while the app runs can produce a corrupt copy

## [1.15.12] — 2026-09-25

### Fixed
- **Backups on remote hosts were never expired, shown, or cleaned up** — an update on a remote host kept its `{name}_old` container and recorded it in that host's state, but the expiry sweep only ever looked at the local daemon and local state, and remote container cards carried no backup field at all. So the backup had no Rollback or Delete button, never appeared on the Backups tab, and never expired: it stayed until someone deleted it by hand — which in turn orphaned its image, since docker-updater never learned the backup was gone. Remote backups now appear on the Backups tab, and a background sweep every 15 minutes expires them and removes their images. It only connects to hosts that actually have a backup outstanding (#28)
- **Containers with a HEALTHCHECK kept a backup on every update, even with backup retention off** — an update watches the new container for about 4 seconds, and a healthcheck that hasn't passed yet keeps the old container rather than destroying the only way back. But almost no healthcheck passes that fast (Docker's default interval is 30s), so every such container kept an `_old` it was never asked to. Those backups are now released automatically as soon as the new container reports `healthy`; one that reports `unhealthy` keeps its backup, since that's exactly when you'd want it. Backups kept because retention is on are unaffected and still last the full window (#28)
- **An updated container on a remote host disappeared from the list until the next check** — it was dropped from that host's results rather than marked current, and with it any backup it had just made. It now stays listed as up to date
- Local backups are now also swept on the 15-minute timer, not only when someone has the dashboard open — on a headless install, a backup waiting on a healthcheck would otherwise have sat there until the next page load

## [1.15.11] — 2026-09-22

### Added
- **Cancel an in-progress update** — a **Cancel update** button on the container card while an image is pulling. Cancellation is honoured *only* during the pull, before the container is stopped or recreated, so a cancelled update leaves the running container completely untouched — the same guarantee a failed pull already gave. The download is genuinely aborted, not just left running in the background. Contributed via PR #27

### Fixed
- **A host you named "Local" became undeletable** — `/api/status` prepends a built-in host with the id `local`, but the id generator only checked *saved* hosts, so a user-added host whose name slugged to `local` collided with it. The Hosts tab then treated it as the built-in host and rendered no Test or Remove button, leaving it stuck there, and its containers double-listed under the shared host key. `local` is now reserved, and the built-in host is identified by an explicit `builtin` flag rather than by its id (PR #27)
- **`SshConfigSetupTests` only worked on Linux** — the tests patched `HOME`, but `ntpath.expanduser()` checks `USERPROFILE` first and ignores `HOME`, so on Windows they resolved to the developer's real `~/.ssh`: failing there, and on a machine with no `~/.ssh/config` actually writing one into it. Both variables are now patched. The full suite passes on Windows again (found while reviewing #27)

## [1.15.10] — 2026-09-17

### Fixed
- **Container cards were unreadable on phones** — the card put its info and its action buttons side by side, and on a narrow screen the badge + Update + Defer + Logs cluster is wider than half the width, so the info column collapsed to a sliver and every chip (size, download, layers, changelog link) wrapped onto its own line. Under 640px the actions now sit on their own row beneath the info, and the `·` separators are dropped so wrapped lines never start with a dot. Desktop layout is unchanged

## [1.15.9] — 2026-09-15

### Changed
- **The update download size now counts only the layers your host doesn't have** — a pull skips any layer already present ("Already exists"), so the old whole-image number overstated the transfer. The checker now reads the new image's config blob for its layer `diff_ids` and compares them against every local image's `RootFS.Layers`, exactly as Docker does; the **↓** chip shows the bytes that will really move, and a new **▤ new/total** layer chip sits beside it, with the full breakdown in the tooltip. Costs one config-blob `GET` per updated container (blob fetches don't count against Docker Hub's pull rate limit) and one inspect per local image, collected once per scan and only when something has an update. Falls back to the whole-image size when the breakdown can't be computed. Contributed by @mayberryjp (#25, #26)

## [1.15.8] — 2026-09-15

### Added
- **Image size on every container card** — the running image's on-disk size sits beside the "Checked … ago" line, and a card with a pending update also shows a blue **↓** chip with the compressed download size of the new image, read from the registry manifest. The two are different units (uncompressed on disk vs compressed transfer), so they're labelled by tooltip rather than shown as a before/after pair. The download size is only looked up for containers that actually have an update, so up-to-date containers add no registry requests and no Docker Hub rate-limit cost. Requested in #24

## [1.15.7] — 2026-09-07

### Added
- **The reclaimable-images list is now per-host** — with more than one Docker host configured, a host picker sits beside **Show reclaimable images** and chooses which daemon you're inspecting. Images are stored per-host, so the list previously only ever showed the machine docker-updater itself runs on, with no indication that the others weren't covered. The delete confirmation names the host too, since removing images on the wrong daemon is irreversible and would otherwise be invisible. Single-host setups are unchanged — no picker appears
- Raised by a user running six hosts, where images orphaned by another tool's pulls had been accumulating on all of them (#23)

### Fixed
- `GET /api/dangling-images` returned **500** for an unknown host instead of 404, unlike `POST /api/prune-images`. Reachable now that a host can be removed while a stale page still has it selected

## [1.15.6] — 2026-09-07

### Fixed
- **A container whose image lost its tag and digest was silently skipped forever** — when an out-of-band `docker pull` moves a tag forward, the image the old container is still running is left behind. On the containerd image store that orphaned image keeps *neither* a tag nor a `RepoDigest`, which is indistinguishable from a locally-built image under the old test — so the container was dropped from every scan, with no log line, no dashboard entry, and no way to tell it apart from "up to date". Reported by a user whose containers sat a full minor version behind across five hosts while the dashboard stayed silent (#23)
- **Update checks now fall back to comparing image IDs** when the local image has no `RepoDigests`. A manifest's config digest is exactly the value Docker reports as an image's `Id`, so a stale container is still detected without a digest to compare. Genuinely locally-built images — no digest but still carrying the tag they were built as — are skipped exactly as before

## [1.15.5] — 2026-09-07

### Fixed
- **Containers could be silently dropped from update checks** — if a container's image could not be inspected (most often because it was pruned out from under a still-running container after an out-of-band pull), it was treated as a locally-built image and skipped from every scan from then on, with no log line and no dashboard entry. Such a container is now checked normally (#23)
- **"Up to date" is no longer claimed on missing evidence** — when the running image's digest can't be read, the checker logged `[ok]`, which is indistinguishable from a real up-to-date result. It now logs `[unknown]` with the reason and leaves the container in the **Not checked** tab instead of asserting it's current (#23)

### Notes
- The update check already compares the digest of the image the container is *actually running*, not the current digest of the local tag — verified against a container left behind by an out-of-band `docker pull` that moved `:latest` forward

## [1.15.4] — 2026-09-04

### Fixed
- **Reclaim progress looked stuck at `0`** — while deleting dangling images, the status line under the button counted up correctly but the button's own label stayed frozen at `Working — 0/N…` for the whole batch. `pollPruneJob()` was only ever handed the status element; the button was never passed in, so nothing updated it until the run finished. Both now advance together. Purely cosmetic, but on a large "select all" batch it made a working operation look hung — which is exactly when you're most likely to cancel it.

### Changed
- **`GITHUB_WEBHOOK_SECRET` is now passed through `docker-compose.yml`** — `/webhook/github` reads it to verify signatures, but the sample compose file never forwarded it, so anyone deploying from it had no way to enable verification without editing the file by hand. Set it in `.env` (already gitignored); blank keeps the previous no-verification behaviour.

## [1.15.3] — 2026-08-28

### Fixed
- **Mounting `~/.ssh` broke the container, both ways** — for multi-host SSH, the README suggests bind-mounting your `~/.ssh` so docker-updater can use your existing keys and `Host` entries. Startup then wrote `~/.ssh/config` unconditionally, which meant: mounted **read-only** (as documented), the write raised `OSError: Read-only file system` and the container died before serving anything; mounted **read-write**, it silently overwrote the config and destroyed the operator's host mappings. It now never writes over an existing config — a mounted one is used exactly as supplied — and a failed write is logged rather than fatal. The default case (nothing mounted) is unchanged: a config is still written so accepted host keys persist in `data/known_hosts` (closes #22)
- Startup now states which is in effect (`Persistent known_hosts: …` vs `Using the mounted /root/.ssh/config as-is`), and warns if a mounted config doesn't set `UserKnownHostsFile` — in that case SSH uses `~/.ssh/known_hosts`, so keys accepted via **Test Connection** won't persist if that path is read-only

## [1.15.2] — 2026-08-03

### Fixed
- **Deferred containers no longer appear in update notifications** — deferring a container moved it to the Deferred tab but had no effect on the scheduled ntfy notification, so it was still listed as an available update every day. The notification list now applies the same active-deferral rule the dashboard uses, so deferring really does mean "stop telling me about this one". Deferrals still expire exactly as before, and the container starts being reported again the day the deferral lapses. If every available update is deferred, no notification is sent at all rather than an empty one. Applies to remote hosts as well as the local one (closes #20)

  **If your notifications suddenly look shorter, this is why.** Deferred containers are no longer listed by name, but the notification says how many are being held back — e.g. `api, db` followed by `(2 deferred, not shown)` — so nothing you deferred months ago quietly disappears. They remain listed in full on the **Deferred** tab. This applies to everyone; there's no setting to turn it off, because a deferral that still notifies you isn't really a deferral. If you actively want the old behaviour, open an issue and say why — it's easy to add a toggle, and worth doing if there's a real use for it.

## [1.15.1] — 2026-07-28

### Fixed
- **Containers whose image is written `docker.io/...` were silently skipped** — only `registry-1.docker.io` serves the Registry v2 API, but an image reference spelled with an explicit `docker.io/` prefix (as Compose files often do) was passed through as the registry host. The digest lookup then failed, and because a container with no resolvable digest is dropped from the update list, it simply appeared under **Unchecked** with no explanation. `docker.io`, `index.docker.io` and `registry.hub.docker.com` are now all normalised to the API host (closes #19)
- **Official images with an explicit registry prefix resolved to the wrong repository** — `docker.io/nginx` was looked up as `nginx` rather than `library/nginx`, so it failed for the same reason. The implicit `library/` namespace is now applied for every Docker Hub spelling, without doubling it when it's already present
- Docker Hub credentials (v1.15.0) now apply to all of those spellings too, not just the bare form

## [1.15.0] — 2026-07-27

### Added
- **Docker Hub authentication** — set `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` (a personal access token, not your password) to authenticate digest checks against Docker Hub. Anonymous access is rate limited per IP — currently 100 manifest requests per hour — and every tracked container costs one request per check, so enough containers or frequent enough checks will exhaust it. Authenticating raises the limit (closes #17)
- **Rate-limit visibility** — the registry's remaining allowance is logged after each check, with a warning when fewer than 10 requests are left, and an explicit message naming the fix if a check is ever rejected with HTTP 429. Previously hitting the limit just looked like checks silently failing
- Credentials are only ever sent to Docker Hub, never to GHCR, LSCR or any other registry, and are never written to `state.json` or the logs. If they're rejected, checks fall back to anonymous access rather than breaking

## [1.14.3] — 2026-07-26

Follow-up to the v1.14.2 safety release, closing the gaps a second review found
in the update/rollback paths.

### Fixed
- **A crash-looping replacement no longer counts as a successful update** — the check two seconds after starting a container accepted `restarting` as success. A container stuck in a crash loop therefore passed, and (with backup retention off) the known-good container it replaced was then deleted. Replacements are now polled a few times and `restarting`, `exited`, `dead` and `unhealthy` are all failures
- **The previous container is kept when health can't be confirmed** — if the image defines a HEALTHCHECK that hasn't passed yet, the update is allowed to stand but the old container is retained as a backup (and tracked, so it appears in the Backups tab and expires normally) instead of being removed. Applies to updates, rollbacks and self-update
- **Self-update no longer races its own replacement into deleting the fallback** — the replacement updater runs startup recovery as soon as it boots, while the helper container is still verifying it. With backup retention off it treated `<name>_old` as an orphan and removed it — the very container the helper would need if verification then failed. The helper now claims that backup before starting the replacement, and finalises or clears the claim afterwards
- **A failed rollback now tries to restore the outgoing container** — if promoting the backup failed (e.g. a name conflict), nothing put the parked container back and the name was left with nothing serving it. Compensation now covers that path too. If the name cannot be freed at all, whichever container holds it is started rather than leaving nothing running — Docker rename/start failures can still require a manual check, which is reported in the update log
- **A failed backup is stopped before being demoted** — it was renamed while still running, so it kept its published ports and the container being restored could not bind them
- **A demoted backup gets its restart policy reset to `no`** — after a failed rollback the promoted backup kept the live restart policy, so a host reboot could start it alongside the real container
- **A rollback interrupted part-way is now recovered on startup** — the outgoing container is parked as `<name>_rollingback` during a rollback, which a scan for `_old` could not see. Startup recovery now restores it, but only when no container currently holds `<name>`
- **Parked containers are excluded from the dashboard** — `<name>_rollingback` was treated as a managed service, so it appeared in update checks and could be picked as a Compose stack sibling to restart

## [1.14.2] — 2026-07-26

Safety release. An audit of the destructive code paths found three ways an
operation could damage a running container; all are fixed here, each with
failure-injection tests.

### Fixed
- **Rollback could destroy a service with nothing to restore** — `apply_rollback` stopped *and removed* the live container before it ever looked for the backup. If the backup was missing, expired, or its image had been cleaned up, the container was already gone and the rollback failed with no way back. Rollback now runs a preflight (backup exists, has an image reference, and that image is still present locally) and aborts with the live container untouched if any check fails. During cutover the outgoing container is renamed aside rather than deleted, and if the backup won't start it is put back into service automatically — so no failure path can leave nothing running
- **A failed image pull no longer replaces a working container** — Docker reports pull failures as an `error` field inside the streamed response rather than raising, so a failed pull (bad credentials, missing tag, network interruption) was logged and then ignored, and the container was recreated anyway. A stream error now aborts before anything is touched, and the pulled tag is verified to resolve to a local image before replacement proceeds
- **Duplicate operations on the same container** — the API checked whether an operation was in flight, released the lock, then started a worker that did the actual claiming, so two rapid requests could both pass and spawn two workers against one container. The claim is now made atomically with the check, shared by update and rollback, and returns `409 Conflict` to the loser
- **Self-update left its own old image behind** — image cleanup ran in the normal update path but not in the self-update helper, so docker-updater was the one container whose superseded image was never reclaimed even with cleanup enabled. The helper now performs the same cleanup (reported by @monkeyotg in #13)

## [1.14.1] — 2026-07-24

### Fixed
- **Single-source translations** — the client-side catalog in `static/i18n.js` was a hand-maintained copy of `static/i18n_messages.json`, with no generator keeping the two in sync. `app.py` now loads the JSON once and injects it into both `templates/index.html` and `templates/login.html` via Jinja `{{ i18n_messages | tojson }}`, so `i18n.js` has no embedded strings left — the two catalogs can no longer drift apart
- **Authentication setup guidance** — the README's Compose auth example didn't make clear that a `.env` file only supplies `${VAR}` substitution values and doesn't automatically inject them into the container's environment. Docs now show the full `environment:` mapping, forced-recreate instructions, and a verification snippet (`docker compose exec ... test -n "$AUTH_USERNAME"`) to confirm the variables actually reached the container before relying on them (thanks @Warm-winter)

## [1.14.0] — 2026-07-21

### Added
- **Bilingual documentation** — added a complete Simplified Chinese README with reciprocal language links and synchronized setup, authentication, language, and deployment guidance
- **Chinese / English UI** — localized dashboard, settings, cards, dialogs, login, and empty states. Auto follows the browser; Settings → Language can force English or 中文. The effective language also controls scheduled and GitHub push-notification wording
- **Custom dialogs** — replaced browser `alert`/`confirm` with theme-aware, keyboard-accessible project modals
- **Optional login** — set `AUTH_USERNAME` and `AUTH_PASSWORD` to require sign-in with a 7-day session; open access remains the default when both are unset

### Fixed
- **Complete Docker image assets** — copy `static/` into the image so favicon and i18n files are available in image-only deployments

## [1.13.0] — 2026-07-15

### Added
- **Theme picker** — a new **Appearance** section in Settings with six themes: GitHub Dark (default), Midnight, Nord, Dracula, Carbon, and **Light**. Applies instantly, and is saved to `state.json` so it persists across restarts and image updates. Rendered server-side, so the page never flashes the previous theme on load. Status colours keep their meaning in every theme — green is always good, red is always a problem — and are re-tuned per theme for contrast (Light uses darker greens/reds so they stay legible on a pale background)
- **Configurable check schedule in Settings** — the check frequency is no longer locked to a daily check set only via an environment variable. A new **Check Schedule** section in Settings offers presets (every 6 hours, every 12 hours, daily, weekly, monthly) with a time picker, plus day-of-week for weekly and day-of-month for monthly — no cron knowledge required. Changes apply immediately to the running scheduler; no container restart needed, and the next scheduled run is shown so it's clear what's in effect (closes #14)
- **Custom cron expressions** — for finer control, the schedule can be set to a standard 5-field cron expression (e.g. `0 3 * * 0` for weekly on Sunday, `0 */6 * * *` for every 6 hours), from the same Settings section or via `CHECK_TIME`
- **`CHECK_TIME` also accepts a cron expression** — previously `HH:MM` only. Plain `HH:MM` still works unchanged, so existing setups need no config change

### Changed
- **Schedule now persists in `state.json`** — a schedule chosen in Settings is stored on the data volume and survives container restarts, recreation, and docker-updater updating itself to a new image. `CHECK_TIME` becomes the *initial default* for a fresh install: once a schedule is saved from the UI, that takes precedence. The startup log now reports the active schedule, where it came from (`settings` or `env`), and the next run time, so there's no ambiguity if the two ever disagree

### Fixed
- An unparsable schedule now falls back to the 03:00 daily default instead of preventing startup; an invalid cron submitted from Settings is rejected with a clear error and leaves the existing schedule untouched

### Internal
- The UI's translucent tints (status badges, banners, chips) were hardcoded `rgba()` values baked to the dark palette's exact RGB. They now derive from the theme's own colours via `color-mix()`, so a theme only needs to define 11 variables. This also fixed three colours that would have been unreadable in Light mode — the update log and changelog body text were a fixed pale grey, and the Compose stack chip a fixed bright purple

## [1.12.3] — 2026-07-14

### Fixed
- **Reclaimable images list not full-width** — the list sat inside a flex row (`.backup-options`) alongside the "Show reclaimable images" button, and flex items don't stretch to fill their container by default — so the list stayed narrower than the rest of the Settings panel, leaving dead space on the right. Made this card's container stack vertically and stretch its children to full width (#13, thanks @monkeyotg)

## [1.12.2] — 2026-07-13

### Fixed
- **Reclaimable images list layout** — the repo name, size, and age columns were crammed together with no fixed alignment, and a long repo name could force horizontal overflow that threw off where the list's scrollbar landed. Rebuilt as a proper grid with fixed-width columns for the ID/size/age and a truncating (ellipsis + hover tooltip) column for the repo name, with `overflow-x: hidden` on the scroll container so the vertical scrollbar stays cleanly on the right edge (#13, thanks @monkeyotg)

## [1.12.1] — 2026-07-12

### Added
- **Repository name shown for reclaimable images** — the "Show reclaimable images" list now displays each image's repo (e.g. `ghcr.io/home-assistant/home-assistant`) instead of just a bare hash. Docker drops the human-readable `:tag` once an image is superseded, but the `RepoDigests` entry recorded at pull time usually survives, so the repo name can still be shown (same technique Portainer uses). Falls back to "unknown image" if no digest reference remains (closes #13 follow-up, thanks @monkeyotg)

## [1.12.0] — 2026-07-11

### Added
- **Remove the old image after an update** — new opt-in Settings toggle (default off). After a successful update, the superseded image is removed to reclaim disk space. Backup-aware by design: while "Keep backup after successful update" is on, the old image is left alone (the `_old` container still references it) and is only removed when that backup is later deleted or expires — the image cleanup hooks into both the manual "Delete backup" action and the automatic expiry sweep, so retention users still get the space back eventually, just later
- **"Show reclaimable images" list** (Settings) — lists dangling (untagged) images with size and age, so you can see exactly what's being removed instead of a black-box prune. Select individual images or "Select all", then "Delete selected". Runs as a background job with live progress (`Working — X/Y…`), so a large "select all" batch of many multi-GB images can't be cut short by a reverse-proxy timeout. Removes images one at a time by ID rather than a blanket `docker image prune`, which as a side benefit avoids colliding with the NAS's own background image cleanup (no more "a prune operation is already running")
- **Named skip reasons** — if an image can't be removed because it's still referenced, the result names the actual blocking container (e.g. *"still used by stopped container 'dispatcharr-redis'"*) instead of a generic error, so it's obvious what to clean up first
- Deliberately **images only** — no volume pruning, and no removal of images still in use by any container or a kept backup (closes #13)

## [1.11.0] — 2026-06-26

### Added
- **Restart the rest of the Compose stack after an update** — new opt-in Settings toggle (default off). When a container started by Docker Compose is updated, its other stack members (same `com.docker.compose.project`) are **restarted** so they pick up the recreated container's new IP/DNS — handy for services that cache a connection to a sibling and would otherwise need a manual `docker compose restart`. Siblings are restarted, not recreated (no image change). Bulk updates within one stack are debounced so the untouched members restart only once, after the updates settle; the updated containers, `_old` backups, docker-updater itself, and any member still mid-update are excluded (closes #12)

## [1.10.4] — 2026-06-25

### Fixed
- **Data loss on update for containers with named volumes** — recreation only restored `HostConfig.Binds`, but Docker Compose stores named volumes in `HostConfig.Mounts` (where `Binds` is null). Updating a compose-managed container therefore recreated it with **no volume attached**, silently discarding its data — e.g. a Grafana update wiping every dashboard. Recreation now also rebuilds `HostConfig.Mounts` (named volumes, `--mount` entries), so volume data survives updates. Bind mounts (`docker run -v`) were unaffected. **If you run docker-updater on compose stacks, upgrade to this version before your next update.** (closes #11)

## [1.10.3] — 2026-06-22

### Fixed
- **Self-update only worked once, then stopped being detected** — detection compared the container hostname against the container ID. That matched on a fresh container, but the recreate step baked the *old* container's auto-generated hostname into the new one, so after the first successful self-update the hostname no longer matched the new container's ID and all later self-updates silently fell back to a normal (failed) update. Two-part fix: (1) detection now reads the real container ID from `/proc/self/mountinfo` (and also matches `Config.Hostname`), and (2) recreate no longer carries over an auto-generated 12-hex hostname, letting Docker assign a fresh matching one (user-set hostnames are still preserved). Works under both `docker run` and docker-compose (#10)

## [1.10.2] — 2026-06-21

### Fixed
- **Persistent false "Update Available" after v1.10.1** — multi-arch tags can publish a new index digest even when the current platform image is unchanged. docker-updater now compares the remote platform manifest's config digest with the local Docker image ID before flagging an update, so index-only churn no longer keeps images like `postgres:16-alpine` or `nextcloud:stable-apache` stuck as updateable.

## [1.10.1] — 2026-06-21

### Added
- **Version display** — the running version now appears next to the title in the header, linked to the changelog

### Fixed
- **Persistent false "Update Available"** — multi-arch images could be flagged as having an update forever, even immediately after pulling. The registry returns the *manifest list* digest while Docker sometimes stores the *platform-specific* digest locally; these never match by design. docker-updater now fetches the manifest list when the digests differ and treats the image as up to date if the local digest is one of the list's platform entries (closes #10)

### Added
- **Compose stack chip** — container cards now show a small **⬡ stackname** chip when the container was started by Docker Compose, read from the `com.docker.compose.project` label. No configuration needed; standalone containers show nothing extra (closes #9)

## [1.9.0] — 2026-06-12

### Added
- **Changelog source override** — for containers whose image lacks an `org.opencontainers.image.source` label, a *Set changelog source…* link now appears on update/deferred cards. Paste a GitHub repo URL; the *What's new?* button replaces it immediately and persists across restarts (closes #8)
- **GHCR auto-detection** — images hosted on `ghcr.io` (e.g. `ghcr.io/owner/repo`) automatically show *What's new?* with no configuration; the GitHub repo is derived directly from the image name
- **Pre-filled dialog for Docker Hub images** — when setting a changelog source manually, the input is pre-filled with a best-guess GitHub URL derived from the image name (`owner/image` → `github.com/owner/image`; official images like `redis` → `github.com/redis/redis`), with a hint to verify before saving

## [1.8.0] — 2026-06-11

### Added
- **Self-update** — docker-updater can now update its own container from the dashboard without manual intervention (closes #7). After pulling the new image, it spawns a short-lived helper container (from the new image) that handles the stop/recreate after the main process exits
- **Rollback for self-update** — the helper renames the old container to `_old` (same as any other update), verifies the new container started, and automatically rolls back to the previous version if it exits immediately
- History entry and optional rollback entry written to `state.json` when the data volume is mounted in the helper

## [1.7.0] — 2026-06-10

### Added
- **Safe backup restart policy** — backup containers (`{name}_old`) have their restart policy set to `no` immediately after creation; a host reboot no longer starts both the live container and its backup simultaneously. The original policy is saved in `state.json` and restored on rollback
- **`_old` containers hidden** — backup containers created by docker-updater are excluded from the update check list and all dashboard tabs

## [1.6.0] — 2026-06-09

### Added
- **Container log viewer** — a *Logs* button on every container card (and Backups tab card) opens the last 200 lines of `docker logs` in a modal, with a running/stopped status pill and a Refresh button
- **Persistent update logs** — the full log from every update and rollback is saved to `data/logs/{name}.log` and accessible via the *Log* button on each history row, even after a container restart
- **Docker client timeout raised to 300 s** — fixes false failures on large LSIO images that run `apt-get` on first boot (e.g. calibre-web), which previously timed out at 60–90 s and triggered a spurious auto-rollback

### Fixed
- Hosts tab form inputs (name, URL) clearing while typing during the poll interval (#6)

## [1.5.0] — 2026-06-08

### Added
- **Multi-arch image** — published for `linux/arm64` in addition to `linux/amd64`; runs on Raspberry Pi and other ARM boards (#4)

### Fixed
- SSH remote hosts failing with a "known_hosts" error on first connection (#5) — the first *Test Connection* click now automatically fetches and saves the remote host key (Trust On First Use via `ssh-keyscan`), stored in `data/known_hosts` and verified on all subsequent connections

## [1.4.0] — 2026-06-04 → 06

### Added
- **Backup retention** — opt-in setting (*Keep backup after successful update*, Settings tab) retains the previous container for a configurable window (default 24 h) so you can roll back even after a clean update
- **Backups tab** — lists active rollback points with *Rollback*, *Delete backup*, and *Logs* buttons; shows time remaining until expiry
- **Crash-safe startup recovery** — on boot, docker-updater reconciles any leftover `{name}_old` containers from interrupted operations: restores the previous version if the primary is down, or cleans up the backup if the new container is running
- Mobile tab bar scrollable on narrow screens

### Fixed
- Static IP addresses now preserved on container recreation (previously dropped)

## [1.3.0] — 2026-06-02 → 03

### Added
- **Multi-host support** — manage containers across multiple Docker hosts (SSH or TCP) from one dashboard; each host shows a connection health indicator and containers appear together with a host chip
- **Smart history icons** — recent updates show ✅ (success), ⚠️ (errored but container running), or ❌ (errored and stopped), each with a running/stopped dot; hover the icon to see the error message
- **Rollback safety net** — before recreating a container, the old one is renamed to `{name}_old`; if the new container fails to start it is removed and the previous version is automatically restored

## [1.2.0] — 2026-05-30

### Added
- **Published to GHCR** — image available at `ghcr.io/liquidguru/docker-updater:latest` via GitHub Actions; no clone required
- **GitHub webhook endpoint** — `POST /webhook/github` receives issue, PR, star, push, and release events and forwards them as push notifications
- **Auto-generated ntfy topic** — if `NOTIFY_URL` is not set, a unique private topic is generated on first run and shown in the dashboard with a Copy button
- Notifications only fire on the scheduled daily check, not on startup or manual *Check Now* runs

## [1.1.0] — 2026-05-23 → 24

### Added
- **Push notifications** — ntfy support via Apprise; configurable with any Apprise-compatible URL
- **Scheduled digest check** — daily cron at a configurable time and timezone (`CHECK_TIME`, `TIMEZONE`)
- **Changelog viewer** — *What's new?* button fetches the last 5 GitHub releases for any image with an `org.opencontainers.image.source` label
- Custom Docker whale favicon
- Log modal opens instantly on click and auto-reconnects if the page is refreshed during an update

### Fixed
- Port binding for containers on compose user-defined networks
- Container networking rewritten to match the Watchtower pattern — preserves ports, static IPs, aliases, and iptables setup on recreation

## [1.0.0] — 2026-05-22

### Added
- Initial release
- Registry digest polling via Docker Registry v2 manifest API — no unnecessary pulls
- Per-container update, defer (7/14/30/90 days or indefinitely), or skip
- Bulk update with checkbox selection
- Live streaming update log modal
- Persistent state (`data/state.json`) — history, deferred decisions, and last-check timestamps survive restarts
- Locally-built images (no `RepoDigests`) automatically skipped
- Multi-registry support: Docker Hub, GHCR, LinuxServer (`lscr.io`), and any Bearer-token registry
