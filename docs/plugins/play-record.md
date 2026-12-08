# Play and Record

Play and Record is [Input Recording](input-recording.md) with a stimulus. It plays a stimulus through one output, over and over, while it records from one or more inputs. Use it, for example, to check what a speaker produces at a microphone, to drive an IR emitter while recording its detector, or to play a signal into a loopback.

Everything about the inputs works exactly as in Input Recording: picking the inputs and their sensors, the target folder, the generator, and reviewing, filtering, listening to and exporting the recordings afterwards. This page covers only what Play and Record adds. A channel calibrated as **Unity**, such as an IR detector or a loopback, is shown in volts and dB re 1 V rather than pascals and dB SPL (see [Units](input-recording.md#units)).

## Recording

Run CFTSCal and select the **Play and Record** workspace. Its Settings panel has Input Recording's fields (see [Recording](input-recording.md#recording)), plus one row for the output:

| Field | What it means |
| --- | --- |
| **Output** *(first dropdown)* | Which physical output plays the stimulus. |
| **Calibration type** *(next dropdown)* | What the output's levels are relative to (see [Output calibrations](#output-calibrations) below). |
| **Calibration** *(last dropdown or field)* | For **Speaker**, which speaker calibration to use. For **Nominal**, the speaker's sensitivity. **Unity** needs nothing more. |

Recordings are saved in their own folder (`play-record` under the calibration folder), so they're listed in Play and Record, not in Input Recording. The list shows the output each one played through and its calibration.

### Output calibrations

The calibration sets what a stimulus level means, and the experiment window labels the levels with it.

| Type | Levels are in | Use it for |
| --- | --- | --- |
| **Speaker** | dB SPL | A speaker with a calibration on file (from [Speaker Calibration](speaker.md)). |
| **Nominal** | dB SPL | A speaker without one, going off its sensitivity: the dB SPL it produces at 1 Vrms, e.g. from its spec sheet. The levels are only as accurate as that number. |
| **Unity** | dB re 1 Vrms | Anything that isn't a speaker, e.g. an IR emitter or a loopback. 0 dB is 1 Vrms; on a sound card, it's 1.0 of full scale, whatever voltage that is on your hardware. |

!!! warning "Levels with Unity"
    With **Unity**, a level of 60 means 60 dB above 1 Vrms, i.e. 1000 Vrms, not 60 dB SPL. Start low (e.g. -20) and work up. On a sound card, a stimulus that would go beyond full scale is refused before anything plays, with a message saying how many dB too high it is.

## Running the recording

Click *Record*. As well as Input Recording's requirements (see [Running the recording](input-recording.md#running-the-recording)), the button needs a complete output calibration: a speaker calibration picked, or a Nominal sensitivity entered.

The experiment window opens as for Input Recording. Before you start it:

1. **Pick the stimulus** under *Equipment > Outputs > Stimulus (epoch)*: tone, noise, chirp, click, or wav file. The choice is remembered for next time.
2. **Set it up** in the *Stimulus settings* panel. Each stimulus has its own settings (level, duration, frequency and so on); the level is labeled with the unit the output's calibration uses. Two settings apply to all of them:

    | Setting | What it means |
    | --- | --- |
    | **interval between stimuli (s)** | Silence from the end of one stimulus to the start of the next. Use 0 for back-to-back stimuli. |
    | **repetitions** | How many times to play the stimulus. 0 plays it until you stop the experiment. With a set number, the experiment stops on its own after the last one. |

3. Start the experiment.

### Saving a stimulus for next time

If you switch between stimuli (e.g., tone bursts on one day, a wav file on another), save each one so you don't have to set it up again. Once the stimulus is set up in the experiment window, choose *Configuration > Preferences > Save*, keep the folder it offers, and name the file after the stimulus (e.g. *toneburst*). After the experiment window closes, the name appears in the **Settings** dropdown above *Record*. Pick it there before clicking *Record*, and the experiment window opens with that stimulus and its settings. *Default* opens it the way it was last set as default (*Configuration > Preferences > Set default*). The choice is remembered.

| Stimulus | Notes |
| --- | --- |
| **tone** | A tone burst, ramped on and off (cosine-squared) so it doesn't click. For a steady tone, use a long duration and an interval of 0. |
| **noise** | Band-limited noise, ramped on and off like the tone. |
| **chirp** | A frequency sweep. |
| **click** | A rectangular pulse. Repeated with an interval, it's a square wave: the duration is the "on" time and duration + interval is the period. |
| **wav file** | Plays a wav file. *normalization* sets how its level is set: *None* scales the file's own values by the level, *RMS* sets its RMS to the level, and *peak* sets its peak. Leave *legacy wav scaling* at *yes* to match stimuli played with earlier versions; *no* uses the corrected scaling. |

## What's saved

Each recording holds the inputs, as for Input Recording, plus:

- the stimulus and all of its settings (saved by psi with the rest of the experiment's settings),
- `stimulus_onsets.csv`: when each stimulus started (`t0`, in seconds from the start of the recording) and how long it was,
- the output and its calibration, in the recording's metadata.
