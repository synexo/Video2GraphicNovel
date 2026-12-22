# Example subtitles

## night_of_the_living_dead.en.srt

English subtitles for *Night of the Living Dead* (1968), timed to the Internet
Archive's `NightOfTheLivingDead_720p.mp4` (item `Night.Of.The.Living.Dead_1080p`,
MD5 `e8a25cd2c0918aaff740f05244cebe3a`).

**License:** [CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/). The film,
and so its dialogue, is in the public domain, and this file is a machine transcript
of it; to the extent anyone holds rights in the file, they are waived under CC0.

**How it was made:** with the open-source [Whisper](https://github.com/openai/whisper)
speech recognition model (MIT license), run on CPU:

```bash
ffmpeg -i NightOfTheLivingDead_720p.mp4 -vn -ac 1 -ar 16000 notld.wav
whisper notld.wav --model small.en --language en --output_format srt \
        --condition_on_previous_text False --fp16 False
```

To save time the audio was transcribed as four parts in parallel (split at silent
moments) and the results joined back together. The joined file was then cleaned up
by script, with no wording edited by hand:

* cues with no real words (".", single letters) and Whisper's well-known silence
  fillers ("You", "Thank you for watching") were dropped;
* a line repeated back to back was merged into one longer cue;
* a cue far longer than its words take to say was shortened from the front, so its
  frame is taken while the line is spoken.

Expect the odd misheard word or name. Fixes are welcome as pull requests.

The same recipe works for any video of your own that has no subtitles.
