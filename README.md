# Minecraft Control Panel

A small web page for running a family or friends Minecraft server from your PC or phone. You don't have to type commands in-game. Built for a parent getting kids where they need to be, not for locking anything down.

Laid out for a phone, in the order people actually ask for things: pick a player in the bar at the top, then:

- **Mode**: Survival, Creative, **❤️ Heal & feed** (full hearts and hunger), **🔦 Night vision** (10 minutes)
- **Teleport**
  - **To a player**: everyone else who's playing, with where they are (refreshes every 5 seconds). Works across dimensions.
  - **To a place**: saved spots (houses, farms, portals) with one-tap teleport. **📌 Save here** saves where the player is standing, no coordinates needed.
  - **🛏️ Respawn here**: sets a player's respawn point to a place
  - **Per-person places** (optional): mark a place as one person's, then filter the list to theirs plus the shared ones. Each browser remembers its filter.
  - **Coordinates** (tucked away): teleport to typed coordinates in any dimension (`~` relative coordinates work), or save them as a place
- **Give**
  - **Gear grid**: iron, diamond or netherite armor (with a shield), sword or tools, one tap each. Diamond and netherite come fully enchanted.
  - **Kits**: an enchanted mace, bow and arrows, elytra and rockets, food, an explorer kit
  - **Most asked for**: one-tap buttons such as 16 golden apples, a totem or 64 fireworks. Edit `FAVOURITES` in `app.py`.
  - **Any item**: type a name such as `golden apple` or `oak_log` and pick an amount, up to 640
- **World**: day/night, clear/rain, Peaceful/Normal difficulty
- **Server**: turn Minecraft off, on or restart it without kicking anyone
  - With players on, the buttons become **Stop/Restart when everyone leaves**. The panel waits until the server is empty, and you can cancel.
  - **Stop now** / **Restart now** warns players in chat and waits 30 seconds first.
  - The world gets 90 seconds to save before stopping (Docker's default is 10).
  - A server stopped from the panel stays off, even after a reboot, until you press **Start**.
- **🗺️ Live map links**: optional, if you also run [squaremap](https://modrinth.com/plugin/squaremap)

## What you need

- A Minecraft server running in Docker with the [`itzg/minecraft-server`](https://github.com/itzg/docker-minecraft-server) image. The panel sends commands through the `rcon-cli` built into that image, and RCON is on by default.
- Docker Compose on the same machine.
- Vanilla commands only, so it works on vanilla, Paper, Fabric and so on. Tested on Paper 26.2.

## Install

On the machine running Minecraft:

```bash
git clone https://github.com/fromchaosimportcalm/minecraft-control-panel.git minecraft-control
cd minecraft-control
cp .env.example .env
nano .env                    # set PLAYERS (and MC_CONTAINER if yours isn't called "minecraft")
docker compose up -d --build
```

Open `http://<server-ip>:8080`.

### Settings (`.env`)

| Setting | What it does |
|---|---|
| `PLAYERS` | Comma-separated usernames the panel can control. Required. |
| `PEOPLE` | Optional. Names places can belong to, e.g. `Mum,Sam,Alex`. People, not accounts, so kids sharing an account still get their own places. Empty keeps one shared list. |
| `MC_CONTAINER` | Your Minecraft container's name (`docker ps`). Default `minecraft`. |
| `PANEL_PORT` | Port for the panel. Default `8080`. |
| `API_TOKEN` | Optional password. The browser asks once and remembers it. |
| `MAP_PORT` | Port of your squaremap, if you have one. Empty hides the map buttons. |
| `VOICES` | Optional. Characters you can chat as from `/backstage` (see below). |

After editing `.env`, run `docker compose up -d`.

Saved places are stored in `data/places.json`, which survives rebuilds and updates.

A scheduled "stop when everyone leaves" lives in memory, so restarting the panel itself cancels it.

## Optional: live map (squaremap)

[squaremap](https://modrinth.com/plugin/squaremap) is a light, Google Maps–style web map with live player dots. It runs as a plugin, so it needs **Paper** (or Purpur and similar forks), not vanilla.

1. Download the build matching your Minecraft version from Modrinth into the server's `plugins` folder.
2. Publish its web port from your Minecraft container. squaremap listens on 8080 inside the container, so pick a different outside port from the panel's. In the Minecraft `docker-compose.yml`:
   ```yaml
   ports:
     - "25565:25565"
     - "8100:8080"     # squaremap
   ```
3. Back up, then recreate the server: `docker compose up -d`. This disconnects anyone playing.
4. Draw everything already explored (CPU-heavy for a minute or two, so do it when nobody's on):
   ```bash
   docker exec minecraft rcon-cli "squaremap fullrender minecraft:overworld"
   docker exec minecraft rcon-cli "squaremap fullrender minecraft:the_nether"
   ```
5. Set `MAP_PORT=8100` in the panel's `.env` and run `docker compose up -d`.

After that the map updates itself as people play.

## Optional: backstage (for the grown-ups)

`http://<server-ip>:8080/backstage` is a page the main panel never links to, so kids using the panel won't find it. It isn't locked, though: set `API_TOKEN` if the kids might go looking. It has these tools:

- **Chat as**: set `VOICES=Shopkeeper,Wizard` in `.env` and you can type in chat as those characters from your phone. It looks exactly like a player talking. Messages are one line, up to 200 characters.
- **Events**: buttons that run your own scripts, such as a scripted visit from a character. Put the scripts and an `events.json` in `data/events/`, which isn't part of this repo:

  ```json
  [{"id": "visit", "label": "Wizard visit", "run": ["python3", "visit.py"],
    "controls": [{"op": "next", "label": "⏭️ Next"}, {"op": "end", "label": "👋 Wrap up"}]}]
  ```

  One event runs at a time, inside the panel container (Python and the `docker` CLI are available). Its output shows on the page. Pressing a control writes its `op` to the file named in the script's `EVENT_CONTROL` environment variable; the script reads and deletes it.
- **Playtime**: each child's Minecraft time left today, with **−15 / −5 / +5 / +15 / +30 min** buttons. This needs a separate daily-allowance timer running on the host; the panel doesn't keep time itself. It reads the timer's folder, mounted into the container and named by `PLAYTIME_DIR`:

  | File | What it is |
  |---|---|
  | `config` | `LIMITS="Sam=30 Alex=45"` (minutes a day) and `DAILY_RESET=06:00` |
  | `used/<name>` | seconds played today (written by the timer) |
  | `extra/<name>` | seconds added or taken away today (written by the panel, from −the limit to +240 min) |

  When time changes for someone who's online, the panel sets their `ptl` scoreboard score (seconds left), which the timer's datapack shows in game. Without `PLAYTIME_DIR` the card doesn't appear. To turn it on without editing this repo's compose file, add a `docker-compose.override.yml` next to it:

  ```yaml
  services:
    minecraft-control:
      environment:
        PLAYTIME_DIR: /playtime
      volumes:
        - /path/to/your/playtime:/playtime
  ```

## Optional: parents page (other families)

If friends' kids play on your server, their parents can look after their own children from `http://<server-ip>:8080/parents` without getting the main panel or backstage. Each family has its own password and only ever sees its own children:

- **Time today** (needs Playtime, above): time left, **−15 / −5 / +5 / +15 / +30 min**, and their child's **daily limit** (5 to 240 minutes, in steps of 5). A child with no limit gets a "Set a limit" button.
- **In the game**, while the child is playing: Survival, Creative, Heal & feed.
- **Teleport** to the child's own saved places (places marked as theirs, see `PEOPLE`).

Add a family on the server (it asks for the password, at least 8 characters, different from every other family's):

```bash
docker exec -it minecraft-control python app.py family add Smiths Sam,Alex
docker exec -it minecraft-control python app.py family list
docker exec -it minecraft-control python app.py family password Smiths   # also signs out their phones
docker exec -it minecraft-control python app.py family remove Smiths
```

Families are kept in `data/families.json` with salted, hashed passwords (never the passwords themselves). A parent signs in with just their password; the phone stays signed in for 30 days. Five wrong passwords from one address lock it out for five minutes. The children's names are their Minecraft names, and don't need to be in `PLAYERS`: keep `PLAYERS` to your own family, so the main panel stays yours.

## Security: read this

- The panel mounts `/var/run/docker.sock` so it can run `docker exec`. That is effectively root on the Docker host. The panel only exposes a fixed set of commands for the players in `PLAYERS`, but treat it as a powerful tool.
- **Never port-forward the panel or the map to the internet.** Use it on your home network, or over a VPN such as Tailscale or WireGuard.
- With `API_TOKEN` empty, anyone on your network can use the panel. That's usually fine at home. Set a password if not, and do set one once other families use `/parents`: their family password only covers `/parents`, not the main panel or backstage.
- Parents outside your home need a way in that isn't port forwarding, such as a VPN (Tailscale, WireGuard) or Cloudflare Access in front of a tunnel.

## Updating and removing

- **Update:** `git pull && docker compose up -d --build`. Your `.env` and `data/` are kept.
- **Remove:** `docker compose down`, then delete the folder. Nothing on the Minecraft server is changed.

## How it works

`app.py` is a small Flask app. Each button maps to a fixed Minecraft command run as:

```
docker exec <MC_CONTAINER> rcon-cli -- <command>
```

- Player names are checked against `PLAYERS`.
- Coordinates must be numbers (`~` allowed for manual teleports).
- Dimensions must be one of the three vanilla ones.
- Server controls only run `docker stop`, `start` and `restart` on `MC_CONTAINER`.
- Item names may only contain letters, numbers and `_`. Enchantments only come from the kits defined in `app.py` (`KITS`, `SPECIALS`).
- Chat-as names must be in `VOICES`; the message is JSON-escaped into a `tellraw`.
- Events run only scripts listed in `data/events/events.json` on the server; the browser picks one by id.
- Playtime changes are for players in the timer's `LIMITS` only, in whole minutes (−60 to 60 at a time), and only ever write `extra/<name>` (and, from `/parents`, that child's entry in `LIMITS`).
- `/parents` requests act only on the signed-in family's own children, checked on every request; teleports only go to places marked as that child's.

Nothing typed in the browser reaches the server console unchecked.

## Licence

MIT. See [LICENSE](LICENSE).
