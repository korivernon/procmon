# procmon for iPhone and iPad

procmon's own app (asked 12/20): the **AI**, **Claude**, **Projects**, **Usage** and **Cloudflare** pages as tabs, a
**weekly** view (AI tab → Last 7 days → Weekly view), Home and Lock Screen **widgets**, a **Live Activity** for the
live 5-hour window (Lock Screen + Dynamic Island), and an evening **bedtime reminder** (10:30 PM by default, Settings)
to start a big overnight Claude Code run.

- Bundle `com.ahiasolutions.procmon` (widgets `.widgets`), App Group `group.com.ahiasolutions.procmon`, team W7NWZ2CVC5.
- Sign-in is procmon's own check (`POST /api/app/sign-in`: ahïa ID's owner, or the procmon password when ahïa ID is
  down). The token lives in the Keychain, shared with the widgets; after that the app opens with Face ID.
- The token opens every existing `/api/*` route (auth.py), so the tabs read the same JSON the web pages do, plus
  `/api/app/glance` and `/api/app/weekly` (native.py).
- Live Activity (off unless turned on in Settings, 12/26): the app starts it for the open window and sends its push token; procmon (native.py `push_loop`)
  pushes the window's figures every 5 minutes, at once (high priority) when the % moves a point, ends it at the reset,
  and with the push-to-start token starts one for each new window. Pushes use the team APNs key
  (`APNS_KEY_PATH` / `APNS_KEY_ID` / `APNS_TEAM_ID` in procmon's .env) through the system curl over HTTP/2.
- Simulator against a test server: `xcrun simctl spawn <udid> defaults write com.ahiasolutions.procmon baseURL http://127.0.0.1:<port>`.

```
scripts/asc.py register     # bundle ids + capabilities (done 12/21)
scripts/asc.py status       # app record and latest builds
scripts/testflight.sh       # archive + upload (needs the App Store Connect record "procmon")
scripts/asc.py testers      # internal group "Me" with the account holder
```

Screenshots: `docs/ios-*.png`.

**Usage › AI API** (12/26): spend by app and use, the model each use gets, and what the providers billed. **Today's limit** there is
the daily AI spending limit (`tripwire.py`); once passed, the AI tab leads with what spent it and *Turn AI back on*. A yellow
project, or one with something down, opens by itself on the Projects tab. Tap a project or a process for
its own page (`process_detail.py`): load now, log, crashes and history, data written, setup.

**Controls** (12/31, `Controls.swift`): Start, Restart, Stop, Run now, Stop this run and Edit (command, folder, schedule and the rest) on a
process's page, and behind **...** beside it in the lists, on this computer or a linked one. They use the web page's own routes; Edit on a
linked computer goes through `nodes.hub_edit`. Test: `tests/controls_check.py`.

**Usage › AI API › Call log** (12/26): every AI call with when, what for, where from, its cost and its share of the total; tap a bar
or an app to filter. The daily limit can be changed on the limit card.

**Usage › AI API › Billed to your keys** (12/26): paste a Claude or OpenAI admin key there (or on the web page) to see everything billed.
procmon checks it with the provider and keeps it on the Mac (`~/.config/procmon/admin_keys.json`, 0600); the phone doesn't store it.

**Projects by computer** (12/29): pick a computer at the top (MacBook Pro, birkbluff, VSERVER...) or see them all, each with its own
projects. The Computers card has each one's system status from `/api/computers` (`computers.py`): CPU, memory, disk, uptime, battery and
what needs a look. A linked computer sends its figures with every check-in, once its procmon is updated.
