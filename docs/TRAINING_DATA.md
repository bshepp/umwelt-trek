# The training table: what it holds, and why its rows are not published

Part of **Silicon Dreaming**.

Every published line was trained on one table. The table itself is not published and will not be.
This page says what is in it, so that the models can be judged without it.

## Why the rows stay private

One row is one minute of one person's day: whether the laptop was on a desk or being carried, how
many radios were around it, what the microphones' levels were, how good the GPS fix was. In order,
the rows are a diary of where the carrier was and when. The label column names places. No amount of
hashing fixes that, so the table stays on the machine that made it. The same holds for the models'
per-minute outputs.

What is published instead:

- the code that makes the table from sensor records, trains a line, calibrates it and applies it
  ([CODE.md](../CODE.md)), with the record format ([RECORDS.md](RECORDS.md)) and an invented data
  set to run it on (`examples/`);
- the models, each with a card giving its held-out scores and its coverage;
- this description;
- one real data set that has no movement in it: the light, pressure and humidity record of a fixed
  window (see the end of this page).

## Size

As used for the lines published on 2026-11-13 (table built 2026-11-06):

| | |
|---|---|
| rows | 45,770, one per minute |
| local days | 36, from 2026-09-24 to 2026-11-05 |
| recording sessions | 64 |
| columns | 162: time, local day, session, labels, carrier class, and 157 measured columns |
| people | one |
| laptops | one |

A day with the collector running all day has 1,440 rows, and the median day in the table does.

## The measured columns

Each column is a one-minute summary of one sensor. A line reads each column at three time scales
(the minute itself and two longer running summaries), which is why a model card lists about three
times as many inputs as the table has columns.

| group | columns | rows with any value | what it is |
|---|---|---|---|
| `aud_` | 51 | 84 % | sound level in nine frequency bands, loudness, spectral centroid and flatness, per microphone (laptop 84 %, USB 57 %, webcam 20 %). No playable audio exists at any stage |
| `imu_` | 28 | 16 % | attitude, motion energy, stillness and magnetic field strength from the orientation box |
| `opt_` | 18 | 1 % | the light plate: brightness, share of light in eight colour bands, infrared share, UV index |
| `gps_` | 16 | 98 % | fix quality per receiver: fix or not, satellites used, dilution, signal strength, speed. **No position** |
| `ble_` | 12 | 90 % | Bluetooth: number of devices, adverts per second, signal statistics, how many are new or gone since the last minute |
| `hue_` | 9 | 19 % | a colour summary from the webcam: colour temperature, saturation, brightness. No image exists at any stage |
| `sys_` | 8 | 100 % | the laptop: battery, mains, load, temperature, fan |
| `wifi_` | 7 | 90 % | WiFi: number of networks, signal statistics, share on 5 GHz, how many are new |
| `spec_` | 3 | 62 % | radio sweep, 1 MHz to 6 GHz: how many bands are active and by how much |
| `light_` | 2 | 28 % | the first window light sensor: brightness and infrared share |
| `rad_` | 2 | 75 % | Geiger counter: counts per second and per minute |
| `usb_` | 1 | 100 % | number of USB devices attached |

The coverage column matters as much as the list. Sensors are built as the project goes, so the
newest ones cover few rows: the light plate first ran two days before the table was built.

What the table never contained: coordinates, device addresses or names, network names, audio,
images. Bluetooth and WiFi identities are salted hashes made by the collector and are used only to
count what changed from one minute to the next. Those hashes are not in the table either.

## Labels

There are two kinds, and both are made by something other than the model's inputs.

**Carrier class**, one per row where known:

| class | rows |
|---|---|
| desk | 38,057 |
| carried in the bag | 1,898 |
| bag set down | 880 |
| vehicle | 41 |
| not labelled | 4,894 |

`desk` comes from the mains supply being connected; the battery columns are then kept out of the
model. The other classes come from the carrier's own notes and marks made during a walk.

**Events and scenes**, as tags on a span of minutes: the dawn, a waterfall on a regular walk, tree
canopy, and about 180 others written by hand. Most tags are ordinary (night, walk, evening, a
phone call); some are the names of places, which is one reason the column is private.

| event | how it is labelled | positives in the table |
|---|---|---|
| dawn | a light sensor at a window: the first minute of the day whose five-minute median passes 10 lux, plus or minus 30 minutes | 10 onsets, 590 minutes |
| waterfall | the carrier's marks on the walk | 8 passes |
| canopy | the carrier's notes | 6 episodes |

A day can be scored for an event only if the sensor that labels it was running that day, so each
line's card gives its own count of days and events. For the dawn, 13 of the 36 days qualify.

## How lines are scored on it

Whole days are held out; no minute of a scored day is seen in training. Scores on the cards are
from those held-out days. Calibration is fitted afterwards, leave one day out.

A line frozen on 2026-11-06 was later scored on nine new dawns it had never seen, without
retraining. It ranked dawn minutes less well there (AUC 0.66 against 0.71 on its card). A third of
its inputs were missing on the new days, because two microphones, the radio sweep and the Geiger
counter were not attached. That result is the honest size of the gap between a held-out score and
a new month.

## Known faults in this table

- **81 rows should not be there.** On 2026-11-02 the collector's location rule released early at a
  place where only position, environment and laptop sensors may run, and other sensors recorded
  for about an hour. The raw records were deleted when it was found. The 81 minute-rows made from
  them were already in the table the published lines were trained on. They will be dropped at the
  next rebuild, and lines trained after that will say so.
- **Two published lines carry columns with zero spread** (a sensor absent on every training day).
  `predict` treats a zero spread as one. Fixed in the trainer for later lines.
- **One person, one laptop, one city, six weeks.** Nothing here supports a claim about other
  hardware or other lives.

## The window record

The one part of the collection that can be published as rows is the record of a sensor that never
moves: the light plate at a window, with a barometer and a humidity sensor beside it. It is the
labelling sensor for the dawn. It holds no radios, no sound and no position.

Its timing gives away roughly where it is, to about the size of a city, from when the sun rises
and sets. That is accepted. Hours when the room behind the window or a neighbour's lamp can be read
from it are a different matter, and the published record is cut to keep those out; its own card
says exactly how.
