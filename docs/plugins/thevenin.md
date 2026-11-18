# Thevenin Calibration

Measures a starship's **Thevenin source**: the sound pressure its speaker would make into a closed, rigid cavity (the source pressure, *Ps*) and how much the speaker's output changes with the load it drives (the source impedance, *Zs*). With the source known, an in-ear recording made with the same starship tells you the impedance of the ear itself, and from it the sound power absorbed by the ear. This is what the MEMR absorbed-power analysis needs.

The source is measured by recording the starship in a set of closed tubes of known shape. A wizard walks you through the tubes one at a time.

## How it works

With the probe in a load of impedance *Z*, the probe microphone measures

*P* = *Ps* · *Z* / (*Zs* + *Z*)

A closed tube's impedance can be calculated from its length and diameter. Recording several tubes gives several equations for the same two unknowns, *Ps* and *Zs*, which are solved at each frequency. The tubes' exact lengths are not known (and the probe's insertion depth changes them a little), so the lengths are adjusted until the tubes agree best with one source.

A source only describes the starship as it was when the tubes were recorded:

- **Same probe and hardware.** The source includes the starship's speaker, its output amplifier and its input chain. Recalibrate after changing any of them, the probe tip or the tubing.
- **Same stimulus.** In-ear recordings must use the same chirp. The workspace fixes the chirp to the one the in-ear calibration uses (250 Hz to 50 kHz, 20 ms, Hann window, 1 ms between chirps, -40 dB re 1 Vrms), so you can't change it by mistake.
- **Same output.** The two speakers of a starship are different sources. Calibrate the output you use.

## What you'll need

- A starship with a current calibration from [Starship Calibration](starship.md). Its microphone calibration puts *Ps* in pascals.
- A set of Thevenin tubes. Two sets are built in, both 3 mm inside diameter, with tubes 30.3, 21.4, 15.2, 10.7, 7.6 and 5.4 mm long:
    - **Steel tubes, plastic end plate**, named `TH-5p6` to `TH-32`;
    - **Brass tubes, brass end plate**, named `TH3-5p6` to `TH3-32`.

    Each name gives the tube's half-wave resonance in kHz (`5p6` is 5.6 kHz).
- About 15 minutes.

## Settings

| Field | What it means |
| --- | --- |
| **Tube set** | Which set of tubes you are using. |
| **Temperature (°C)** | Air temperature. It sets the speed of sound in the tubes; 1 °C changes it by about 0.2%. |
| **Starship** (beside each connection's name) | The starship plugged into this connection. It must have a current calibration. |
| **dB gain** | The gain set on the starship's microphone amplifier (20 or 40). |
| **primary / secondary** | Which of the starship's speakers to calibrate. |

## Calibrating

Click **Calibrate…** under the connection. The wizard opens:

1. **Start.** Check the summary (starship, output, gain, tube set and where the recordings are saved), check that the probe tip is clean and the probe tube is not blocked, and click **Start >**.
2. **One page per tube**, longest first:
    1. Insert the probe into the tube until it seals, and click **Record**.
    2. psi opens the same recording as Starship Check, with the stimulus already set. Click **Start**, wait for it to finish, and close psi. Don't change the stimulus settings: a recording with another stimulus is rejected.
    3. Remove the probe, insert it again, and click **Record** a second time.

    The two recordings must agree to within -20 dB (the difference between them must be at least 20 dB below their level from 4 to 16 kHz). If they don't, the probe was not seated the same way both times: reseat it and record again. Once two recordings agree, **Next >** is enabled. The plot shows every recording (solid) with its noise floor (dotted); the shaded band is 4 to 16 kHz.

    If a tube is missing from your set, tick **Leave this tube out**. At least three tubes are needed; use all six if you can.
3. **Fitted source.** After the last tube the source is fitted from the two agreeing recordings of each tube, averaged, and every tube is checked:
    - **Fitted length.** A tube whose fitted length is more than 20% from its nominal length is probably the wrong tube (neighboring tubes differ by about 40%).
    - **Leave-one-out error.** Each tube's impedance is predicted from a source fitted to the other tubes. A tube that misses by more than 35% doesn't agree with them; record it again.

    Click **Record … again** to go back to a tube with a problem. When you are satisfied, click **Accept and save**.

Closing the wizard ends the calibration. The recordings already made are kept on disk, but the calibration is not resumed: the next one starts from the first tube.

## Reviewing the results

The plots show the calibrations ticked in the list:

- **Source pressure**: *Ps* for 1 Vrms at the speaker, in dB SPL.
- **Source impedance**: |*Zs*| in dB re 1 MPa·s/m³.
- **Fit residual**: how well one source explains all the tubes, in dB (lower is better). It should be well below -20 dB from 4 to 16 kHz.

The list's **Fit residual** column is the median residual from 4 to 16 kHz.

## Where the files are

Each calibration is a folder `thevenin/<starship>/<date-time>/` in the calibration folder:

| File | Contents |
| --- | --- |
| `thevenin.csv` | The source, one row per frequency: *Ps* (Pa per V, and dB SPL for the chirp), *Zs* (Pa·s/m³), the fit residual, and whether each frequency is reliable. |
| `thevenin.json` | How the source was measured: stimulus, temperature, tube radius, fitted tube lengths, accuracy, and every recording used. |
| `metadata.json` | Starship, output, gain, tube set and the recordings of each tube. |
| `tubes/<tube>/<date-time>/` | Each psi recording. |
| `tube_stimulus.preferences` | The stimulus settings psi was started with. |

A calibration closed before **Accept and save** has only the `tubes` folder and is not listed. Its recordings can still be fitted by hand:

```
python -m cftscal.thevenin <folder> --probe <starship> --output <folder> --plot
```

To use a source in Python:

```python
from cftscal import thevenin
source = thevenin.TheveninSource.load('<calibration folder>')
ear = source.ear_impedance(thevenin.load_chirp_response('<in-ear recording>'))
```

## Troubleshooting

!!! tip "Common problems"
    - **The two recordings of a tube never agree.** The probe is sliding or the tip is not sealing. Check the tip, and insert the probe to the same depth each time.
    - **Little signal** (noted on the tube page). The seal leaks, the probe tube is blocked, or the speaker is not connected.
    - **A tube's fitted length is far from nominal.** The wrong tube was used, or the tube set selected in Settings is wrong.
    - **The fit residual is high everywhere.** Usually one bad tube: look for the tube with the largest leave-one-out error and record it again.
