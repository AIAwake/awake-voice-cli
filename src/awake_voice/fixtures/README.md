# Synthetic selftest speech

The original test script is “The garden is quiet today. A yellow bird sings
beside the window.” It was synthesized locally using the Kal diphone voice
in Flite v2.2, commit `e9e2e37c329dbe98bfeb27a1828ef9a71fa84f88`. No private
recordings, credentials or live transcription data were used. The generated
fixture is available under CC0 1.0 to the extent the project holds rights in
it. The upstream notices for the synthesizer and voice are preserved in
[FLITE-LICENSE.txt](FLITE-LICENSE.txt).

```sh
flite -voice kal -t 'The garden is quiet today. A yellow bird sings beside the window.' -o voice.wav
ffmpeg -i voice.wav -af apad=pad_dur=0.8 -ar 16000 -ac 1 -c:a pcm_s16le -fflags +bitexact selftest.wav
```

- [Flite v2.2 release](https://github.com/festvox/flite/tree/v2.2)
- [Kal diphone voice source and notice](https://github.com/festvox/flite/blob/v2.2/lang/cmu_us_kal/cmu_us_kal.c)
- [CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/)
