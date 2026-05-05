# Align and crop data acquired during pianist performance

This repo is based on [align-videos-by-sound](https://github.com/align-videos-by-sound/align-videos-by-sound.git) by @hhsprings and @jeorgen.  
Their package is based on [alignment_by_row_channels.py](https://github.com/allisonnicoledeal/VideoSync/blob/master/alignment_by_row_channels.py) by Allison Deal.

## Requirements

Locally install [align-videos-by-sound](https://github.com/align-videos-by-sound/align-videos-by-sound.git) repository. The script `mm_alignment.py` should be put in the same folder as `setup.py`, `requirements.txt` etc. from the repo *align-videos-by-sound*.

## Required Data Structure

All data acquired during recording session must be structured in a folder like this:

```
pianist_name/
├── emg/
│   ├── mozart_1/
│   │   └── *emg.csv
│   ├── mozart_2/
│   ├── scelta_1/
│   ├── scelta_2/
│   ├── schubert_1/
│   ├── schubert_2/
│   ├── schumann_1/
│   └── schumann_2/
├── midiaux/
│   ├── mozart_1/
│   │   ├── *midi.csv
│   │   ├── *audio.csv
│   │   ├── *.wav
│   │   └── *.mid
│   ├── mozart_2/
│   └── [...]/
├── mocap/
│   └── [...]/
│       └── *.csv
└── video/
    └── [...]/
        └── *.mp4
```

The new aligned and cropped data must be saved in a folder named `pianist#N` (change `#N` for the progressive number in the dataset). The new structure will be:

```
pianist#N/
├── mozart_1/
│   ├── *.mid
│   ├── *.wav
│   ├── *.mp4
│   ├── *emg.csv
│   └── *.csv  (mocap)
├── mozart_2/
│   ├── *.mid
│   ├── *.wav
│   ├── *.mp4
│   ├── *emg.csv
│   └── *.csv  (mocap)
└── [...]/
```

## Script

```bash
cd align-videos-by-sound
python mm_alignment.py
```

This script:

1. Calculates exact video start time with ms precision *(skips this step if `video_start_time.csv` is already generated)*
2. Aligns and crops all data to a common start time and common end time, saving them to a new folder.

