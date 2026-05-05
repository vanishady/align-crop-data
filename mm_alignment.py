from pathlib import Path
import tkinter as tk
from tkinter import filedialog
import subprocess
import shutil

import pandas as pd 
from align_videos_by_soundtrack.align import SyncDetector
from align_videos_by_soundtrack.utils import check_and_decode_filenames
from datetime import timedelta

def get_video_start_time(audio_csv, audiotrack, videotrack):
    file = pd.read_csv(audio_csv)
    audio_start_time = pd.to_datetime(file["start_timestamp"].iloc[0])
    print(f"Audio start time: {audio_start_time} seconds")

    file_specs = check_and_decode_filenames([audiotrack, videotrack], min_num_files=2)
    with SyncDetector() as det:
        result = det.align(file_specs)

    audio_trim = result[0]["trim"]
    video_trim = result[1]["trim"]

    # Calcola il tempo di inizio del video
    video_start_time = audio_start_time + timedelta(seconds=float(audio_trim - video_trim))

    return video_start_time


# Choose base acquisition folder and output folder via dialog
_root = tk.Tk()
_root.withdraw()

print("Select the base acquisition folder (containing midiaux, video, emg, mocap subfolders):")
base_folder = Path(filedialog.askdirectory(title="Select base acquisition folder"))
if not base_folder or not base_folder.is_dir():
    raise SystemExit("No base folder selected, exiting.")

# obliged structure !!!
aux_folder   = base_folder / "midiaux"
vid_folder   = base_folder / "video"
emg_folder   = base_folder / "emg"
mocap_folder = base_folder / "mocap"

print("Select the output folder for aligned data:")
aligned_folder = Path(filedialog.askdirectory(title="Select output folder for aligned data"))
if not aligned_folder or not str(aligned_folder).strip():
    raise SystemExit("No output folder selected, exiting.")

_root.destroy()

#*****************************************************************************************

# get video start time and save to csv
for subdir in sorted(aux_folder.iterdir()):
    if not subdir.is_dir():
        continue

    vid_subdir = vid_folder / subdir.name

    # se in vid_subdir c'è già il file video_start_time.csv, salta
    if (vid_subdir / "video_start_time.csv").exists():
        print(f"video_start_time.csv già presente in {vid_subdir}, skipping")
        continue

    aux_csv = next(subdir.glob("*audio.csv"), None)
    aux_wav = next(subdir.glob("*.wav"), None)
    vid_mp4 = next(vid_subdir.glob("*.mp4"), None)


    if not all([aux_csv, aux_wav, vid_mp4]):
        print(f"File mancanti in {subdir.name}, skipping")
        continue

    vst = get_video_start_time(str(aux_csv), str(aux_wav), str(vid_mp4))
    print(f"{subdir.name} → video start time: {vst}")

    out_csv = vid_subdir / "video_start_time.csv"
    pd.DataFrame([{"video_start_time": vst}]).to_csv(out_csv, index=False) #print video start time to csv


#*****************************************************************************************

# now use midi start time (1 second earlier than midi start?) as common start time
# and cut video, audio, emg and mocap accordingly.

EMG_SR = 1000
AUDIO_SR = 44100
VIDEO_FPS = 50
MOCAP_FPS = 120 

for subdir in sorted(aux_folder.iterdir()):
    if not subdir.is_dir():
        continue

    emg_subdir = emg_folder / subdir.name
    vid_subdir = vid_folder / subdir.name
    mocap_subdir = mocap_folder / subdir.name

    midi = next(subdir.glob("*.mid"), None)
    midi_csv = next(subdir.glob("*midi.csv"), None)
    aux_wav = next(subdir.glob("*.wav"), None)
    aux_csv = next(subdir.glob("*audio.csv"), None)
    vid_mp4 = next(vid_subdir.glob("*.mp4"), None)
    vid_csv = next(vid_subdir.glob("*.csv"), None)
    mocap_csv = next(mocap_subdir.glob("*.csv"), None)
    emg_csv = next(emg_subdir.glob("*.csv"), None)

    if not all([midi, midi_csv,aux_csv, aux_wav, vid_mp4, vid_csv, mocap_csv, emg_csv]):
        print(f"File mancanti in {subdir.name}, skipping")
        continue

    # start times
    file = pd.read_csv(midi_csv)
    midi_start_time = pd.to_datetime(file["internet_timestamp"].iloc[0]).tz_localize(None)
    midi_end_time = pd.to_datetime(file["internet_timestamp"].iloc[-1]).tz_localize(None)

    file = pd.read_csv(aux_csv)
    audio_start_time = pd.to_datetime(file["start_timestamp"].iloc[0]).tz_localize(None)

    file = pd.read_csv(vid_csv)
    video_start_time = pd.to_datetime(file["video_start_time"].iloc[0]).tz_localize(None)

    file = pd.read_csv(mocap_csv, header=None, nrows=1)
    mocap_start_time = pd.to_datetime(file.iloc[0, 11], format="%Y-%m-%d %I.%M.%S.%f %p").tz_localize(None)

    file = pd.read_csv(emg_csv, sep=";", encoding="utf-8-sig")
    emg_start_time = pd.to_datetime(file["TIMESTAMP"].iloc[0].strip()).tz_localize(None)
    
    # common start time, 1 second before midi start time
    common_st = midi_start_time - timedelta(seconds=1)
    common_et = midi_end_time + timedelta(seconds=1) # 1 second after last note off


    #*****************************************************************************************

    # Cut data to common start time & end time 
    # save into new folder, using pianist > rec1 > datas 
    out_subdir = aligned_folder / subdir.name
    out_subdir.mkdir(parents=True, exist_ok=True)


    # cut/pad EMG
    emg_df = pd.read_csv(emg_csv, sep=";", encoding="utf-8-sig")
    emg_ss_idx = round((common_st - emg_start_time).total_seconds() * EMG_SR)
    emg_et_idx = round((common_et - emg_start_time).total_seconds() * EMG_SR)

    if emg_ss_idx >= 0: # EMG starts before common_st: cut the beginning
        emg_cut = emg_df.iloc[emg_ss_idx:emg_et_idx].copy().reset_index(drop=True)
    else: # EMG starts after common_st: pad the beginning with NaN
        pad_rows = -emg_ss_idx
        padding = pd.DataFrame(float("nan"), index=range(pad_rows), columns=emg_df.columns)
        emg_cut = pd.concat([padding, emg_df.iloc[0:emg_et_idx]], ignore_index=True)

    emg_cut.loc[0, "TIMESTAMP"] = str(common_st) # update timestamp to common start time

    emg_cut.to_csv(out_subdir / emg_csv.name, index=False)
    print(f"{subdir.name} → EMG cut: {len(emg_cut)} samples ({len(emg_cut) / EMG_SR:.2f}s)")

    # cut/pad mocap
    # OptiTrack format: 6 metadata rows, then column header row, then data (Frame, Time (Seconds), ...)
    with open(mocap_csv, "r") as f:
        mocap_meta_lines = [next(f) for _ in range(6)]
    mocap_df = pd.read_csv(mocap_csv, skiprows=6, low_memory=False)

    mocap_ss_sec = (common_st - mocap_start_time).total_seconds()
    mocap_et_sec = (common_et - mocap_start_time).total_seconds()

    if mocap_ss_sec >= 0: # mocap started before common_st: slice rows by Time
        mocap_cut = mocap_df[
            (mocap_df["Time (Seconds)"] >= mocap_ss_sec) & (mocap_df["Time (Seconds)"] <= mocap_et_sec)
        ].copy().reset_index(drop=True)
    else: # mocap started after common_st: pad beginning with NaN frames
        pad_frames = round(-mocap_ss_sec * MOCAP_FPS)
        padding = pd.DataFrame(float("nan"), index=range(pad_frames), columns=mocap_df.columns)
        mocap_end = mocap_df[mocap_df["Time (Seconds)"] <= mocap_et_sec].copy()
        mocap_cut = pd.concat([padding, mocap_end], ignore_index=True)

    out_mocap = out_subdir / mocap_csv.name # write output preserving original metadata header rows
    with open(out_mocap, "w", newline="") as f:
        f.writelines(mocap_meta_lines)
    mocap_cut.to_csv(out_mocap, mode="a", index=False)
    print(f"{subdir.name} → mocap cut: {len(mocap_cut)} frames ({len(mocap_cut) / MOCAP_FPS:.2f}s)")

    # cut/pad audio
    audio_ss = (common_st - audio_start_time).total_seconds()
    audio_to = (common_et - audio_start_time).total_seconds()
    out_audio = str(out_subdir / aux_wav.name)
    if audio_ss >= 0:  # audio started before common_st: cut
        subprocess.run([
            "ffmpeg", "-y",
            "-i", str(aux_wav),
            "-ss", str(audio_ss), "-to", str(audio_to),
            out_audio
        ], check=True)
    else:  # audio started after common_st: pad silence at beginning
        pad_ms = round(-audio_ss * 1000)
        total_dur = (common_et - common_st).total_seconds()
        subprocess.run([
            "ffmpeg", "-y",
            "-i", str(aux_wav), "-to", str(audio_to),
            "-af", f"adelay={pad_ms}:all=1,atrim=duration={total_dur}",
            out_audio
        ], check=True)
    print(f"{subdir.name} → audio: {audio_ss:.3f}s – {audio_to:.3f}s")

    # cut/pad video
    video_ss = (common_st - video_start_time).total_seconds()
    video_to = (common_et - video_start_time).total_seconds()
    out_video = str(out_subdir / vid_mp4.name)
    if video_ss >= 0:  # video started before common_st: cut (frame-accurate, re-encodes)
        subprocess.run([
            "ffmpeg", "-y",
            "-i", str(vid_mp4),
            "-ss", str(video_ss), "-to", str(video_to),
            out_video
        ], check=True)
    else:  # video started after common_st: pad black frames + silence at beginning
        pad_dur = -video_ss
        total_dur = (common_et - common_st).total_seconds()
        subprocess.run([
            "ffmpeg", "-y",
            "-i", str(vid_mp4), "-to", str(video_to),
            "-vf", f"tpad=start_duration={pad_dur}:start_mode=black",
            "-af", f"adelay={round(pad_dur * 1000)}:all=1,atrim=duration={total_dur}",
            out_video
        ], check=True)
    print(f"{subdir.name} → video: {video_ss:.3f}s – {video_to:.3f}s")

    # just copy midi file to output folder
    shutil.copy2(midi, out_subdir / midi.name)
    print(f"{subdir.name} → midi copied")



    
