# JAFO radios: what the RGV station listens to

Status as of **2026-11-30** for the McAllen station (`jafo.local`, Raspberry Pi 5). This file explains what each radio does, how to check it, what we tried, and what's planned. For the install-time profiles, see `SDR_PROFILES.md`.

## At a glance

| Radio | Antenna | Job | Program | Status |
|---|---|---|---|---|
| **Airspy R2** (USB `1d50:60a1`) | Discone feed | LRGVRRS P25 trunked system (city/county police, fire, EMS) only | `jafo-recorder` (trunk-recorder, `~/jafo-data/config/config.json`) | Running |
| **HackRF One** (USB `1d50:6089`, serial `…909864c82c8257cf`) | Rooftop discone (via splitter) | **Band-hopper:** McAllen ISD Police (home on school days) ⇄ RGV railroad (home otherwise) ⇄ GMRS/FRS + UHF business ⇄ CB (AM) | `jafo-recorder-hop` (second trunk-recorder, driven by `pi/services/sdr_hop.py`) | Running (added 2026-11-30) |
| **RTL-SDR** (USB `0bda:2838`, serial `NOAA01`) | Shared feed | ADS-B 1090 MHz ⇄ ACARS ~131 MHz, smart time-share; NOAA on demand | `readsb`, `jafo-acars`, `jafo-noaa`, run by `jafo-sdr-timeshare` | Running |

All recorded calls go through the normal pipeline: processor (voice-activity filter, Opus) → Groq transcription → upload → hub enricher → jafo.live.

## 1. Airspy R2: P25

- **Source:** center 853.7 MHz at 10 MS/s, so the window is about 849–858 MHz. Gains: LNA 14, mixer 12, IF 13. `digitalRecorders: 5`. No analog recorders.
- **System `lrgvrrs`:** P25 Phase I. Control channels are McAllen and Pharr (851.0675, 851.3375, 851.075, 851.3125, 852.9625). Talkgroups come from `talkgroups.csv` (the RadioReference export).
- **Don't add analog conventional channels here.** On the Airspy, each one processes the full 10 MS/s stream itself, at roughly **20–45% of a core per channel**.
  - On 2026-11-30, seven of them (800 MHz interop plus McAllen ISD) pushed the recorder to 156% of a core. The Pi reached 83–85°C and throttled itself to 1.5–2.25 GHz.
  - Both were removed. McAllen ISD moved to the HackRF, where the same two channels cost about 4%.
- **800 MHz national interop channels: parked.** 8CALL90 and 8TAC91–94 (talkgroups 90801–90805) are in `config/interop-800-channels.csv`. Bring them back only as a HackRF band (center about 852.0 MHz at 4.8 MS/s covers all five), not on the Airspy.

## 2. HackRF One: band-hopper

The HackRF runs its **own** trunk-recorder instance, so hopping never interrupts the Airspy's P25. It listens to one band at a time:

| Band | Name / shortName | Center | Rate | Channels | Talkgroups | Dwell (min / quiet / max) |
|---|---|---|---|---|---|---|
| RGV railroad (home) | `rail` / `rgvrail` | 160.98 MHz | 4.8 MS/s | 6: UP Brownsville Sub 160.740 and 160.410, Rio Valley Switching 161.115, UP industrial leads 161.355 and 161.400, AAR 97 161.550 | 90161–90166 | 300 s / 120 s / 1800 s |
| McAllen ISD Police (home Mon–Fri 06:30–18:00) | `misd` / `misd-pd` | 856.62 MHz | 2.4 MS/s | 2: dispatch 857.2125, tactical 856.0375 | 908571–908572 | 300 s / 180 s / 3600 s |
| GMRS/FRS + UHF business | `uhf` / `gmrs-biz` | 462.98 MHz | 4.8 MS/s | 52: GMRS/FRS 1–7 and 15–22, business pool 461.4125–463.7125, itinerant 464.500 and 464.550 | GMRS 904001–904022, business 905001+ | 180 s / 90 s / 900 s |

- **How it hops:** it stays on a band for at least `min_dwell`, then moves on once nothing has been recorded for `quiet` seconds. After `max_dwell` it moves at the next gap in traffic.
  - It always returns to **home**: McAllen ISD on school days (Mon–Fri 06:30–18:00, set by `home_schedule`), rail otherwise.
  - From home it visits the other bands in turn.
- **Heat guard:**
  - At 80°C or above (`JAFO_HOP_HOT_STAY`), it won't leave home for a band with a higher sample rate.
  - At 83°C or above (`JAFO_HOP_HOT_HOME`), it heads home at the next gap in traffic.
  - The current temperature is in `state.json`.
  - "Activity" means files being written or folders changing in `recordings/<shortName>/`.
- **Configuration:** bands are in `config/hop-bands.json`; edit that file, not the generated configs.
  - Generated configs and `state.json` (current band, since, last activity) are in `~/jafo-data/config/hop/`.
- **Gain:** amp off, LNA 32, VGA 30. In a sweep this gave NOAA 162.400 at +32 dB over a −63 dB floor.
- **Center frequencies:** the centers avoid the HackRF's center-frequency (DC) spike. At 4.8 MS/s its analog filter passes about ±1.75 MHz.
- **Medical channels are excluded:** MED channels 463.000–463.1875 carry patient reports and are deliberately left out.
- **Kernel setting:** needs `kernel.shmmni=32768` (in `/etc/sysctl.d/90-jafo-shm.conf` and `scripts/harden-pi.sh`). GNU Radio buffers are shared-memory segments, and 50+ channels exceed the default of 4096, crashing with `bad_alloc` / `vmcircbuf: No space left on device`.
- **Load:** McAllen ISD about 4% of a core, rail about 10%, UHF about 30% (52 channels; around 70% for the first minute).
- **Publishing:** GMRS/FRS and business calls are **public on jafo.live** (Drew's decision, 2026-11-30), with the usual personal-detail redaction.
  - Watch whether the enricher turns walkie-talkie chatter into bogus incidents.
- **History:** UHF business was tried once before (Oct 13, 672 recordings), and nothing useful reached the hub. Much business radio is now digital (DMR/NXDN) or encrypted, which an analog FM recorder can't decode.

### CB radio (AM) and private traffic

- **The CB band** (`cb`, `kind: "am"`) runs **RTLSDR-Airband**, not trunk-recorder, because trunk-recorder only demodulates FM. It was built from source into `/usr/local/bin/rtl_airband` (v7.0.1, SoapySDR plus NFM; source in `~/src/RTLSDR-Airband`).
  - Settings: center 27.195 MHz (between channels 19 and 20) at 2.4 MS/s, all 40 channels AM (`config/cb-channels.csv`, talkgroups 927001–927040). Gain `AMP=14,LNA=24,VGA=30`.
  - Each transmission becomes an MP3 in `~/jafo-data/am-raw/`. The hopper's AM adapter thread turns each one into a 16 kHz WAV plus a trunk-recorder-style JSON in `recordings/cb/…`, so jafo-processor treats it like any call: speech filter, transcription, upload.
  - Channels 36–40 are mostly sideband (SSB), which AM decoding can't make intelligible.
- **Private category:** CB, GMRS/FRS and business channels are named **`Private · …`** (for example "Private · CB 19", "Private · GMRS 20").
  - The hub enricher (`incidents.enrich_call`) gives any `Private…` call a plain one-line summary from the transcript. It never creates incidents or units from these calls and makes no LLM call.
  - The transcripts are shown publicly (PII-scrubbed at display), per Drew's choice.
- **Live listening:**
  - `rtl_airband` also mixes all CB channels into a live MP3 stream sent to **Icecast** on the Pi (`icecast2`, port **8001**, mount `/cb.mp3`, max 8 listeners). The source password is in `~/jafo-data/config/icecast-source.secret`; the admin password is only in `/etc/icecast2/icecast.xml`.
  - The stream only exists while the HackRF is on CB.
- **Hold:** the hopper has a small control API on `:8755`, guarded by the `X-Jafo-Hop-Secret` header = `JAFO_HOP_SECRET`, which is set in both the Pi and hub `.env`.
  - `GET /state` returns the current state.
  - `POST /hold {"band":"cb","minutes":15}` holds a band; `minutes: 0` releases it.
  - A hold makes the hopper jump to that band and stay until it expires.
- **On jafo.live:**
  - `/api/live/cb` (public) returns CB counts for the last 10 and 60 minutes, a heat level (quiet / warm / hot), per-channel counts, the 25 most recent CB calls, and the HackRF's current band.
  - `POST /api/live/cb/listen` (admin) holds CB for 15 minutes; `{"stop":true}` releases it.
  - `/api/live/cb/stream` (admin) relays the Pi's Icecast over Tailscale, two listeners at most.
  - Hub env: `JAFO_HOP_CONTROL_URL=http://100.66.142.15:8755`, `JAFO_CB_STREAM_URL=http://100.66.142.15:8001/cb.mp3`, `JAFO_HOP_SECRET`.
  - On the station itself (jafo.local), the same two routes talk to the local hopper and redirect to `http://jafo.local:8001/cb.mp3`.
- **Console:**
  - The **CB chip** in the top bar (key `c`) shows transmissions in the last 10 minutes. Grey means quiet, amber means warm (1 or more), and pulsing red means hot (5 or more).
  - The chip's panel shows busy channels and recent clips with play buttons.
  - The panel's **Listen live** button holds CB, starts the stream about 6 seconds later (retrying while the HackRF switches), and renews the hold every 10 minutes while it plays. **Stop** releases it.

## 3. RTL-SDR: ADS-B / ACARS / NOAA

- **Smart time-share:** `jafo-sdr-timeshare`, with `JAFO_TIMESHARE=45:10` (ADS-B seconds : ACARS seconds) and `JAFO_TIMESHARE_SMART=1`. It skips ACARS when no airliners are in range below FL250.
- **Manual modes:** `sudo bash ~/jafo/scripts/sdr-mode.sh adsb|acars|noaa|auto|status`. Any manual mode pauses the time-share; `auto` resumes it.
  - `voice` mode is obsolete now that the HackRF covers rail.
- **ADS-B output:** readsb (`/etc/default/readsb`, `--device 0`) → `jafo-adsb-serve` → hub `jafo-adsb-bridge`. The hub merges the Pi's aircraft with the cloud feeds (adsb.lol → adsb.fi → airplanes.live).
- **ACARS output:** acarsdec → `jafo-acars-upload` → hub `/api/ingest/acars`.
- **NOAA:** `jafo-noaa` (rtl_fm + multimon-ng, SAME alerts on 162.400). jafo.live already gets NWS alerts online, so this only adds a little speed.

## Checking on it

```bash
ssh -i ~/.ssh/jafo_pi pi@100.66.142.15            # from the hub
systemctl status jafo-recorder jafo-recorder-hop jafo-sdr-timeshare
cat ~/jafo-data/config/hop/state.json              # which band the HackRF is on
sudo journalctl -u jafo-recorder-hop -f            # hops: "→ rail", "quiet … moving on"
sudo journalctl -u jafo-recorder -f                # P25 + school PD
bash ~/jafo/scripts/sdr-mode.sh status             # RTL mode
vcgencmd measure_temp; vcgencmd get_throttled      # heat: 0x…8 at the end = throttling now
top -o %CPU                                        # trunk-recorder x2 are the big users
```

**P25 reception quality:** use decode errors per minute of audio, from `freqList[].error_count` in each call's metadata.
- The baseline was about 195–200 per minute on 2026-11-30, and it was unchanged after the HackRF went in.
- `signal`/`noise` in the call metadata are always 999, so they're useless here.

**Heat and processor time:** Pi 5 throttles at about 85°C (`throttled` ends in 8, and `measure_clock arm` drops below 2.4 GHz).
- Normal is 70–76°C with the recorder at about 50–100% of a core.
- If it climbs, cut conventional channels on the Airspy first.

## Things that went wrong (and the fix)

| When | What | Fix |
|---|---|---|
| 2026-11-30 22:11 | Plugging in the HackRF knocked the Airspy off USB. trunk-recorder hung in "stopping flow graph" and recorded nothing for about 5 minutes. | `sudo systemctl restart jafo-recorder`. **After any re-cabling, check that calls are still arriving.** |
| 2026-11-30 22:24 | The UHF band crashed on startup (`bad_alloc`, shmget ENOSPC). | `kernel.shmmni=32768` |
| 2026-11-30 22:30 | Seven Airspy conventional channels: recorder at 156% of a core, 83°C, throttled to 1.5 GHz. | Removed the interop channels. Still 84.8°C with McAllen ISD plus the UHF band, so McAllen ISD moved to the HackRF and the heat guard was added. Back to 2.4 GHz at 76–80°C. |

## Planned / ideas (not done)

- **Setup wizard and radio planner (Drew's request, 2026-11-30):**
  - Detect plugged-in radios by USB ID and serial, and ask once which antenna each has.
  - Tell the owner what they can listen to with that hardware in their area, with recommendations.
  - Let them pick jobs: P25 system, ADS-B, ACARS, rail, school PD, GMRS/business, CB, NOAA and so on. Support for each is built in.
  - Assign jobs to radios within a processor and heat budget, calibrate (RTL frequency drift from the P25 control channel, gains), write all configs with backups, and roll back automatically if P25 stops decoding.
  - Re-run on boot, on USB hotplug, and after relocate.py.
  - This replaces `detect-sdrs.sh` profile picking.
- **Fourth radio: RTL-SDR with its own antenna.** Waiting on a cable run so it gets a proper antenna instead of an indoor whip.
  - Best use: **ADS-B full time** (6.9 cm 1090 MHz whip, or a 1090 antenna with a filter). The antenna-fed RTL would then do **ACARS full time**, ending the time-share. VDL2 (`dumpvdl2`) could follow.
  - Run all four radios from a **powered USB hub**.
- **Morning ADS-B check:** at night the Pi only heard 0–3 aircraft per 10 minutes, even before the antenna change. Compare `air_positions` rows with source `local`/`verified` on the hub in daylight, against the same hours on 2026-11-30.
- **Squelch tuning:** if any hop band records static, raise its `squelch` (for example −50 → −45) in `config/hop-bands.json` and restart `jafo-recorder-hop`.
- **Is McAllen ISD still analog and in the clear?** Check after the first school day: `ls ~/jafo-data/recordings/misd-pd` and the hub feed. If nothing arrives, the channels may have gone digital or encrypted.
- **McAllen ISD full time:** a whip RTL would hear these strong local signals well. That's an option for the fourth radio if you want McAllen ISD all day without hopping.
- **Cooling:** the Pi runs at 76–81°C with just P25 on a busy evening. Before adding anything heavy, check the active cooler and airflow, and keep the HackRF and USB hub from heating the Pi.
- **Other options** (ranked in conversation, 2026-11-30):

  | Option | Hardware it needs |
  |---|---|
  | Neighbourhood weather stations (rtl_433, 433/915 MHz, weather sensors only) | Whip RTL |
  | UAT 978 MHz small planes | Dedicated RTL |
  | AIS and marine VHF | High antenna; Brownsville is about 90 km away |
  | APRS | — |
  | Meteor-M satellite cloud pictures | — |
  | Drone Remote ID | ESP32, not an SDR |
  | Lightning | Blitzortung kit |

- **Never decode:** pagers (ECPA, patient information), cellular, encrypted traffic, tire-pressure sensors, utility meters.
- **Dedicated rail RTL (alternative):** `scripts/add-rail-rtl.sh` was written for a dedicated rail RTL before the HackRF arrived. It's unused now; keep it in case the HackRF moves elsewhere.

## Files

| Path | What |
|---|---|
| `~/jafo-data/config/config.json` | Airspy trunk-recorder config (P25 only). Backups: `config.json.bak-*` |
| `config/misd-pd-channels.csv`, `config/interop-800-channels.csv` | Airspy conventional channel files |
| `config/hop-bands.json`, `config/rail-channels-rgv.csv`, `config/gmrs-business-channels.csv` | HackRF hopper bands and channels |
| `pi/services/sdr_hop.py`, `pi/systemd/jafo-recorder-hop.service` | Hopper |
| `pi/services/sdr_timeshare.py`, `scripts/sdr-mode.sh` | RTL time-share and manual modes |
| `scripts/add-rail-rtl.sh` | Dedicated rail RTL setup (unused alternative) |

`relocate.py` and the profile copies rewrite `config.json`. The hopper bands (`config/hop-bands.json`) are RGV-specific: change or stop `jafo-recorder-hop` after a relocation.
