# kidtv - Chrome TV time limiter for Ubuntu

**Release: 2026.12.20.2** (see [Release id](#release-id))

> **AI-generated project.** The code and this documentation were written by an AI assistant (Claude, by Anthropic) in a conversation with the project owner. The prompts that produced it are listed in the [Prompt log](#prompt-log). The service runs as root, so read the code before installing it on your own machine.

Limits how long a child can watch video in Chrome (YouTube, YouTube Kids, anything that plays media) on an Ubuntu machine, without touching the network. The machine can keep working as a media server while the child's playback is paused when time is up.

- **Daily allowance** (default 2 hours), counted only while video is actually playing.
- **Quiet windows** when TV is not allowed (default 21:00-07:00 sleep and 13:00-15:00 nap).
- **Rest breaks** for the eyes: after each watching slice (default 20 min) playback is paused for a rest time (default 15 min). Both are configurable.
- **Easy extension** from a phone: add time, lift the quiet windows for a while, end a break early, or make the current slice longer.
- **Web page** for status, daily actions and all settings. No password (see [Security](#security)).
- Runs as a root `systemd` service, so the child's account cannot stop it or change its settings.

## How it works

Chrome publishes its media player on the desktop D-Bus using the standard MPRIS interface. `kidtv` polls it every 2 seconds through `playerctl`, running as the child's user:

1. If the player says **Playing** and playback is allowed, the elapsed seconds are added to today's counter.
2. If the player says **Playing** and playback is *not* allowed (quiet window, allowance used up, or a rest break), it is **paused** immediately and a short notification is shown on screen.
3. When the watching slice is full (20 minutes of playing by default), a rest break starts. See [Rest breaks](#rest-breaks).
4. Optionally, if the child keeps pressing play (5 pauses within a minute by default), Chrome is closed. This is **off by default**.

Nothing else on the machine is affected: other users, services and the network are untouched.

## Rest breaks

The child should not watch the whole allowance in one go. `kidtv` splits it into **watching slices** with a **rest time** after each one (defaults: 20 minutes of watching, then 15 minutes of rest).

- **The slice counts only real playback.** A paused video does not use up the slice.
- **Warning first.** 2 minutes before the slice ends, a notification says that rest time is coming. When the slice ends, playback is paused (hard cut) and a notification says when TV is back.
- **During a break** anything that starts playing is paused again within about 2 seconds. A break lasts the full rest time on the clock and does **not** use up the daily allowance.
- **After the break** a fresh slice starts.
- **The last slice can be shorter.** If less allowance is left than a full slice, the allowance simply runs out and no break is started at the very end.
- **Parent actions do not skip a break.** "Add time" and "lift quiet windows" leave the break running. Use **End break now** to end it early (this starts a fresh slice), or **+5 min watching** to make the current slice longer (the extra time applies to that one slice only, and cannot be used during a break).
- **A long pause by the child counts as rest too.** If the child pauses the video himself and plays nothing for a whole rest time (15 minutes by default), for example during lunch or a quiet window, the unfinished slice is dropped and a fresh one starts with the next playback. A shorter pause does not reset anything: the slice simply continues. The time already watched stays in "used today".
- **Rest time never uses up the allowance.** Only seconds of real playback are counted, so "left today" stays the same during a break and during any pause.
- **Survives restarts.** The slice counter and the running break are saved, so restarting the service or the machine does not give a free slice.
- **Each day starts fresh**: a new day has a fresh slice and no break, like the used time.
- **"Close Chrome if the kid keeps pressing play"** also counts the pauses made during a break.

With 20/15, a full 2-hour allowance is 6 slices and 5 breaks: the breaks alone take 75 minutes, so the whole day's TV takes about 3 h 15 min on the clock. If the child starts late, the sleep window can arrive before the allowance is used up.

Turn the feature off with the *Rest breaks* checkbox in the settings.

## Requirements

- Ubuntu (any version with systemd and a desktop session for the child's account)
- Python 3 (standard library only)
- `playerctl` and `libnotify-bin` (for `notify-send`)
- Chrome or Chromium running in the child's own desktop session
- The child's account is a normal user **without `sudo`**

## Install

Copy the files to the machine, then:

```bash
sudo apt install playerctl libnotify-bin

sudo install -m 755 kidtv.py /usr/local/bin/kidtv
sudo cp kidtv.service /etc/systemd/system/

sudo systemctl daemon-reload
sudo systemctl enable --now kidtv
```

Check that it runs:

```bash
systemctl status kidtv
journalctl -u kidtv -f
kidtv status
```

Then open `http://<server-ip>:8731/` on your phone.

### Check that Chrome is visible first

Log in as the child, play a YouTube video, and run:

```bash
playerctl -l                  # should list chromium.instanceNNNN
playerctl -p chromium status  # Playing / Paused
playerctl -p chromium pause
```

If the player name does not start with `chrome` or `chromium`, `kidtv` will not see it.

### Update to a new version

```bash
sudo install -m 755 kidtv.py /usr/local/bin/kidtv
sudo cp kidtv.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl restart kidtv
kidtv version        # should show the release id of the files you copied
```

Settings and today's counters are kept.

An existing install that updates from a version without rest breaks gets the new settings at their defaults, so **rest breaks (20 min watching, 15 min rest) are on right after the update**. Untick *Rest breaks* on the web page to turn them off.

### Uninstall

```bash
sudo systemctl disable --now kidtv
sudo rm /etc/systemd/system/kidtv.service /usr/local/bin/kidtv
sudo rm -r /var/lib/kidtv
sudo systemctl daemon-reload
```

## Using the web page

Open `http://<server-ip>:8731/` and bookmark it on your phone. It refreshes every 5 seconds.

| Section | What it does |
|---|---|
| Status card | Time left today, progress bar, whether TV is allowed or blocked (and why), the current watching slice (for example "12:30 of 20:00") or the break countdown, whether something is playing now |
| Add time today | +15 / +30 / +60 minutes, or a custom number to add or remove |
| Rest breaks | **End break now** (starts a fresh slice) and **+5 min watching** (makes the current slice 5 minutes longer). Each button is greyed out when it does not apply |
| Sleep / nap times | Lift the quiet windows for 30 min, 1 h or 2 h; switch them back on; reset today's used time |
| Settings | All options from the table below |

**Yellow cards show what to use.** A card is highlighted yellow and marked "active now" while its event is blocking TV: **Add time today** when the daily allowance is used up, **Rest breaks** during a rest break, **Sleep / nap times** inside a quiet window. Several cards can be yellow at once (for example a break inside the nap window), and the status badge at the top then lists every reason. If the child asks for more TV, just use the yellow card(s): when more than one is yellow, each blocking reason has to be dealt with.

"Add time" bonuses and "lift quiet windows" apply to **today only**. Used time and bonuses reset at midnight.

## Command line

```bash
kidtv status            # used / left today, blocked or not
kidtv version           # the release id, for example "kidtv 2026.12.20.2"
sudo kidtv extend 60    # +60 minutes today (a negative number removes time)
sudo kidtv unlock 90    # ignore the quiet windows for 90 minutes
sudo kidtv lock         # cancel unlock
sudo kidtv reset        # set today's used time back to 0
sudo kidtv skip-break   # end the running rest break now (starts a fresh slice)
sudo kidtv extend-slice 5   # make the current watching slice 5 minutes longer (default 5)
```

The command line shows and changes the same state as the web page.

## Settings

Changed on the web page (stored in `/var/lib/kidtv/config.json`). The daemon picks changes up within about 2 seconds, with no restart.

| Setting | Default | Notes |
|---|---|---|
| Kid's Linux account | `sofy` | Must exist, cannot be `root`. The first-run default comes from `KIDTV_USER` in the service file |
| Daily allowance (minutes) | `120` | 0-1440 |
| Quiet windows | `21:00-07:00`, `13:00-15:00` | One per line, `HH:MM-HH:MM`. A window may cross midnight |
| Warn when minutes left | `10, 2` | A short on-screen notification. Empty for no warnings |
| Rest breaks | **on** | Eye rest between watching slices, see [Rest breaks](#rest-breaks) |
| Watch slice (minutes) | `20` | 1-480 |
| Rest time after each slice (minutes) | `15` | 1-480 |
| Warn before a break (minutes) | `2` | 0-60. 0 = no warning. Must be shorter than the watch slice |
| Close Chrome if the kid keeps pressing play | **off** | If on, Chrome is closed after the pauses below |
| ...after this many pauses within a minute | `5` | 2-50 |
| Chrome process name | `chrome` | `chrome` for Google Chrome, `chromium` for Chromium. Only used when closing Chrome |

Defaults apply when `config.json` does not exist yet, and to any setting that is missing from it (for example after an update that adds new settings). Values already saved are kept: change them on the web page, or delete `/var/lib/kidtv/config.json` and restart to go back to all defaults.

### Service environment variables

Set in `kidtv.service` (run `sudo systemctl daemon-reload && sudo systemctl restart kidtv` after changing).

| Variable | Default | Meaning |
|---|---|---|
| `KIDTV_USER` | `sofy` | First-run default for the kid's account |
| `KIDTV_PORT` | `8731` | Web page port |
| `KIDTV_BIND` | `0.0.0.0` | Web page address. Use a LAN address or `127.0.0.1` to restrict it |
| `KIDTV_STATE` | `/var/lib/kidtv/state.json` | Daily counters |
| `KIDTV_CONFIG` | `/var/lib/kidtv/config.json` | Settings |

## Home Assistant

The web page has a small JSON API, so Home Assistant can add time with a button or automation:

```yaml
rest_command:
  kidtv_extend_60:
    url: "http://<server-ip>:8731/api/extend"
    method: POST
    content_type: "application/json"
    payload: '{"minutes": 60}'
```

Other endpoints:

| Endpoint | Method | Body |
|---|---|---|
| `/api/status` | GET | |
| `/api/config` | GET | |
| `/api/config` | POST | any subset of the settings, e.g. `{"daily_allowance_min": 90}` |
| `/api/extend` | POST | `{"minutes": 30}` (negative removes time) |
| `/api/unlock` | POST | `{"minutes": 60}` |
| `/api/lock` | POST | `{}` |
| `/api/reset` | POST | `{}` |
| `/api/skip-break` | POST | `{}` (error 400 if no break is running) |
| `/api/extend-slice` | POST | `{"minutes": 5}` (1-120; error 400 during a break or when breaks are off) |

`/api/status` also reports `blocked_by` (a list with any of `quiet`, `allowance`, `break`), `reasons` (the matching texts), `release`, `breaks_enabled`, `slice_used_sec`, `slice_len_sec` and `break_left_sec`.

POST requests must have `Content-Type: application/json`.

## Files

| Path | Purpose |
|---|---|
| `/usr/local/bin/kidtv` | The program (daemon, web page and command line in one file) |
| `/etc/systemd/system/kidtv.service` | systemd unit |
| `/var/lib/kidtv/config.json` | Settings (root-owned) |
| `/var/lib/kidtv/state.json` | Today's used time, bonuses, current slice and running break (root-owned) |

## Troubleshooting

**Playback is not paused.** Run `journalctl -u kidtv -f` while a video plays. If you never see `paused ...` lines when blocked, check `playerctl -l` as the child (see [above](#check-that-chrome-is-visible-first)). The child must be logged in to a desktop session: the service needs `/run/user/<uid>/bus`.

**Time is not counted.** `kidtv status` shows "Used today". Only seconds with status *Playing* count. A paused or buffering tab does not.

**TV is paused and the status says "rest time until ...".** That is a rest break. It ends at the shown time, or use **End break now** on the web page (`sudo kidtv skip-break`). To stop breaks completely, untick *Rest breaks* in the settings.

**No notifications appear.** Install `libnotify-bin`. Pausing works without it. GNOME may show a notification for less than 10 seconds because it uses its own timeout. This is normal.

**The web page does not open.** Check `ss -ltn | grep 8731` (is something else on the port?), `journalctl -u kidtv` for "web interface NOT started", and the firewall: `sudo ufw allow from 192.168.0.0/16 to any port 8731` (adjust the range to your network).

**"No such Linux user" when saving settings.** The account name must match `getent passwd <name>` exactly.

**Two videos at once.** Chrome reports one active media session per player, so `kidtv` acts on every Chrome player it can see, but a second tab may be missed if Chrome does not list it.

## Security

This is designed for a small child, not a determined teenager.

- The web page has **no password**. Anyone on your network who knows the address can use it. Keep the address off the child's devices.
- The child's account must be a **normal user without `sudo`**, otherwise it could stop the service.
- `kidtv` controls Chrome's media playback only. It does not block other browsers or players. Remove them or restrict the child's account if that matters.
- The service runs as root so the settings and counters cannot be edited by the child. It only runs `playerctl`, `notify-send` and (optionally) `pkill` as the configured user.

## Limits

- It pauses; it cannot stop a child from pressing play again. Enable *Close Chrome if the kid keeps pressing play* if that happens.
- Time is counted per day on this machine. Other devices are not counted.
- Counting needs the service to be running. If the machine is off, nothing is counted.

## Release id

Every file of the project carries the same release id: `kidtv.py`, `kidtv.service` and `README.md`.

- **Format:** `YYYY.MM.DD.N` (calendar versioning): the release date, plus a number that counts the releases made on that date, starting at 1. For example `2026.12.20.2` is the second release made on 20 December 2026 (the first one that day ended in `.1`).
- **Where to see it:** `kidtv version`, the footer of the web page, `release` in `/api/status`, and the first line of `journalctl -u kidtv` after a start.
- **Where it is written:** at the top of `kidtv.service` and `README.md`, and in `kidtv.py` as `RELEASE` (and in its docstring). A new release changes all of them together.

## Prompt log

All prompts the project owner sent while building this project, in order, exactly as written (typos included). Assistant replies are not included.

### Prompt 1

```text
I need to limit time when my kid watching TV in Google Chrome (youtube, youtubekids). Say 2 hours per day, easily prolongable by parents (me). What are ways to do it?
```

### Prompt 2

```text
Device is running Ubuntu. Network should not be disabled - it is media server and should work instantly.
```

### Prompt 3

```text
Could you check Chrome's API that can start/stop playing media? I think it will be enough to stop player (and keep it stopped until allowed by schedule) when limit is reached. Also, child is not allowed to watch TV during 2 periods:
1) sleep time (21:00-7:00)
2) nap time (13:00-15:00)
```

### Prompt 4

```text
Please write script using method 1
```

### Prompt 5

```text
Here are responces from playerctl, all commands working:
sofy@mediaserver:~$ playerctl -l
chromium.instance1841
sofy@mediaserver:~$ playerctl -p chromium status
Paused
sofy@mediaserver:~$ playerctl -p chromium play
sofy@mediaserver:~$ playerctl -p chromium pause
```

### Prompt 6

```text
Please add functionality to script:
Configuration (quiet windows, kid's account) and commands for everyday use should be exposed via web interface on some particular free port, so I can control it via my mobile, without showing it to kid - this level of security is enough for my 4 years old kid.
```

### Prompt 7

```text
Exellent - service working. Now, could you add something:
1) If possible, make notify-send messages disappearing after 10 seconds. Now these messages are persistent.
2) Create final documentation in MD format (such as README.md)
3) Create zip-file of this project, so I can download all files at once.
4) Change default user from "kid" to "sofy"
5) Set default for "Close Chrome if the kid keeps pressing play" to unchecked.
```

### Prompt 8

```text
Please create short description (up to 350 characters) of this project for github
```

### Prompt 9

```text
Mention in README that this project is AI-generated. Also add all my prompts to separate section in README, without your replies.
```

### Prompt 10

```text
lets discuss about the following functionality (do not add it yet to code until I approve final version):
kid should not watch all allowed time in a row - there are should be interrupts to give rest to eyes. Both: watching time slices and interrupt time should be configurable with defaults: watching slice: 20min, rest time - 15min. What are your thoughts about this? Feel free to give me your enhancements/proposal.
```

### Prompt 11

```text
"Natural rest counts as rest" - no. The rest enhancements - Ok.
Questions:
1 - agree
3 - agree
4 - agree
5 - keep it

Please update and give me zip.
```

### Prompt 12

```text
Please add release id into each file of the project, including README.md. Compose release id using date and incremental number, may be something else that commonly used in release id.
```

### Prompt 13

```text
Ok, I installed new release into production. So far, it works.
A few notes about possible bugs:
1) Please ensure that "left today" time does not include "rest breaks" time.
2) If kid pressed "pause" by himself and consequent break is over, a new slice should start, not old slice continued. So kid will watch full slice until next break, instead of watching couple of minutes and then having a big break again.
```

### Prompt 14

```text
New feature request: highlight one of, or combination of, whatever event has happened:
"rest breaks", "sleep/nap times", "Add time today" by yellow color. So it will be easier to find what time should be added if kid asks for extra time. Now only first row shows what is happening now (break, sleep time, or total time is over), then user should find corresponding button, which is inconvenient.
```
