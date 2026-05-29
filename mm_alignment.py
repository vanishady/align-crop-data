from pathlib import Path
import tkinter as tk
from tkinter import filedialog
import subprocess
import wave

import mido
import pandas as pd
from align_videos_by_soundtrack.align import SyncDetector
from align_videos_by_soundtrack.utils import check_and_decode_filenames
from datetime import timedelta

EMG_SR = 1000
AUDIO_SR = 44100
VIDEO_FPS = 50
MOCAP_FPS = 120
DURATION_TOLERANCE_MS = 20.0


def to_naive_timestamp(value):
    ts = pd.to_datetime(value)
    if ts.tzinfo is not None:
        return ts.tz_localize(None)
    return ts


def ffprobe_duration_seconds(media_path):
    proc = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=nokey=1:noprint_wrappers=1",
            str(media_path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return float(proc.stdout.strip())


def ffprobe_video_frame_count(video_path):
    proc = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-count_frames",
            "-select_streams", "v:0",
            "-show_entries", "stream=nb_read_frames",
            "-of", "default=nokey=1:noprint_wrappers=1",
            str(video_path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    out = proc.stdout.strip()
    return int(out) if out else 0


def normalize_event_type(series):
    return (
        series.astype(str)
        .str.strip()
        .str.lower()
        .str.replace(" ", "_", regex=False)
        .str.replace("-", "_", regex=False)
    )


def get_midi_note_bounds_from_csv(midi_csv_path):
    file = pd.read_csv(midi_csv_path)

    if "event_type" not in file.columns or "internet_timestamp" not in file.columns:
        raise ValueError(
            f"{midi_csv_path} must contain 'event_type' and 'internet_timestamp' columns"
        )

    event_type_norm = normalize_event_type(file["event_type"])
    timestamp_series = pd.to_datetime(file["internet_timestamp"], errors="coerce")

    valid_time_mask = timestamp_series.notna()
    if not valid_time_mask.any():
        raise ValueError(f"No valid internet_timestamp values found in {midi_csv_path}")

    note_on_mask = event_type_norm == "note_on"
    note_off_mask = event_type_norm == "note_off"

    valid_note_on = file[note_on_mask & valid_time_mask]
    valid_note_off = file[note_off_mask & valid_time_mask]

    if valid_note_on.empty:
        raise ValueError(f"No NOTE_ON events found in {midi_csv_path}")
    if valid_note_off.empty:
        raise ValueError(f"No NOTE_OFF events found in {midi_csv_path}")

    midi_zero_time = to_naive_timestamp(timestamp_series[valid_time_mask].iloc[0])
    midi_start_time = to_naive_timestamp(valid_note_on["internet_timestamp"].iloc[0])
    midi_end_time = to_naive_timestamp(valid_note_off["internet_timestamp"].iloc[-1])

    if midi_end_time < midi_start_time:
        raise ValueError(
            f"NOTE_OFF time earlier than NOTE_ON time in {midi_csv_path}: "
            f"start={midi_start_time}, end={midi_end_time}"
        )

    return midi_zero_time, midi_start_time, midi_end_time


def build_tempo_segments(mid):
    merged = mido.merge_tracks(mid.tracks)
    ticks_per_beat = mid.ticks_per_beat
    tempo = 500000
    abs_tick = 0
    abs_sec = 0.0
    segments = [{"tick": 0, "sec": 0.0, "tempo": tempo}]

    for msg in merged:
        delta_tick = msg.time
        abs_tick += delta_tick
        abs_sec += mido.tick2second(delta_tick, ticks_per_beat, tempo)
        if msg.type == "set_tempo":
            tempo = msg.tempo
            segments.append({"tick": abs_tick, "sec": abs_sec, "tempo": tempo})

    return segments


def seconds_to_tick(seconds, segments, ticks_per_beat):
    if seconds <= 0:
        return 0

    for idx, seg in enumerate(segments):
        next_seg = segments[idx + 1] if idx + 1 < len(segments) else None
        if next_seg is None or seconds < next_seg["sec"]:
            delta_sec = seconds - seg["sec"]
            delta_tick = mido.second2tick(delta_sec, ticks_per_beat, seg["tempo"])
            return int(round(seg["tick"] + delta_tick))

    return 0


def tick_to_seconds(abs_tick, segments, ticks_per_beat):
    if abs_tick <= 0:
        return 0.0

    for idx, seg in enumerate(segments):
        next_seg = segments[idx + 1] if idx + 1 < len(segments) else None
        if next_seg is None or abs_tick < next_seg["tick"]:
            delta_tick = abs_tick - seg["tick"]
            delta_sec = mido.tick2second(delta_tick, ticks_per_beat, seg["tempo"])
            return seg["sec"] + delta_sec

    return 0.0


def find_midi_note_window_seconds(mid):
    merged = mido.merge_tracks(mid.tracks)
    ticks_per_beat = mid.ticks_per_beat
    tempo = 500000
    abs_sec = 0.0

    first_note_on_sec = None
    last_note_off_sec = None

    for msg in merged:
        abs_sec += mido.tick2second(msg.time, ticks_per_beat, tempo)

        if msg.type == "set_tempo":
            tempo = msg.tempo
            continue

        if msg.is_meta:
            continue

        if msg.type == "note_on" and getattr(msg, "velocity", 0) > 0:
            if first_note_on_sec is None:
                first_note_on_sec = abs_sec
        elif msg.type == "note_off" or (msg.type == "note_on" and getattr(msg, "velocity", 0) == 0):
            last_note_off_sec = abs_sec

    if first_note_on_sec is None or last_note_off_sec is None:
        raise ValueError(f"No valid note_on/note_off window found in {mid.filename}")

    start_sec = first_note_on_sec - 1.0
    end_sec = max(start_sec, last_note_off_sec + 1.0)
    return start_sec, end_sec, first_note_on_sec, last_note_off_sec


def trim_midi_to_window(midi_in_path, midi_out_path, src_start_sec=None, src_end_sec=None):
    mid = mido.MidiFile(str(midi_in_path))
    segments = build_tempo_segments(mid)
    ticks_per_beat = mid.ticks_per_beat

    first_note_on_sec = None
    last_note_off_sec = None
    if src_start_sec is None or src_end_sec is None:
        src_start_sec, src_end_sec, first_note_on_sec, last_note_off_sec = find_midi_note_window_seconds(mid)
    else:
        src_start_sec = float(src_start_sec)
        src_end_sec = float(src_end_sec)
        _, _, first_note_on_sec, last_note_off_sec = find_midi_note_window_seconds(mid)

    if src_end_sec < src_start_sec:
        raise ValueError(
            f"Invalid MIDI trim window: start={src_start_sec}, end={src_end_sec}"
        )

    prepad_sec = max(0.0, -src_start_sec)
    content_start_sec = max(0.0, src_start_sec)
    content_end_sec = max(content_start_sec, src_end_sec)

    content_start_tick = seconds_to_tick(content_start_sec, segments, ticks_per_beat)
    content_end_tick = seconds_to_tick(content_end_sec, segments, ticks_per_beat)
    content_len_tick = max(0, content_end_tick - content_start_tick)

    base_tempo = segments[0]["tempo"] if segments else 500000
    prepad_tick = int(round(mido.second2tick(prepad_sec, ticks_per_beat, base_tempo)))

    out_target_sec = src_end_sec - src_start_sec
    out_target_tick = prepad_tick + content_len_tick

    out_mid = mido.MidiFile(type=mid.type, ticks_per_beat=ticks_per_beat)

    for track in mid.tracks:
        abs_tick = 0
        events = []
        meta_at_start = set()

        for msg in track:
            abs_tick += msg.time

            if msg.is_meta and msg.type in {"set_tempo", "time_signature", "key_signature", "track_name"}:
                if abs_tick <= content_start_tick and msg.type not in meta_at_start:
                    events.append((0, msg.copy(time=0)))
                    meta_at_start.add(msg.type)

            if abs_tick < content_start_tick:
                continue
            if abs_tick > content_end_tick:
                break
            if msg.type == "end_of_track":
                continue

            out_abs_tick = prepad_tick + (abs_tick - content_start_tick)
            events.append((out_abs_tick, msg.copy(time=0)))

        events.append((out_target_tick, mido.MetaMessage("end_of_track", time=0)))
        events.sort(key=lambda x: x[0])

        out_track = mido.MidiTrack()
        prev_tick = 0
        for ev_tick, ev_msg in events:
            delta = max(0, int(ev_tick - prev_tick))
            out_track.append(ev_msg.copy(time=delta))
            prev_tick = ev_tick

        out_mid.tracks.append(out_track)

    out_mid.save(str(midi_out_path))

    out_segments = build_tempo_segments(out_mid)
    actual_end_tick = max((sum(msg.time for msg in track) for track in out_mid.tracks), default=0)
    actual_duration_sec = tick_to_seconds(actual_end_tick, out_segments, ticks_per_beat)

    return {
        "target_duration_sec": out_target_sec,
        "actual_duration_sec": actual_duration_sec,
        "window_start_sec": src_start_sec,
        "window_end_sec": src_end_sec,
        "prepad_sec": prepad_sec,
        "first_note_on_sec": first_note_on_sec,
        "last_note_off_sec": last_note_off_sec,
    }


def add_report_row(rows, take, modality, target_ms, actual_ms, count, rate_hz):
    delta_ms = actual_ms - target_ms
    passed = abs(delta_ms) <= DURATION_TOLERANCE_MS
    rows.append(
        {
            "take": take,
            "modality": modality,
            "target_ms": round(target_ms, 3),
            "actual_ms": round(actual_ms, 3),
            "delta_ms": round(delta_ms, 3),
            "tolerance_ms": DURATION_TOLERANCE_MS,
            "pass": passed,
            "count": count,
            "rate_hz": rate_hz,
        }
    )
    return passed


def get_video_start_time(audio_csv, audiotrack, videotrack):
    file = pd.read_csv(audio_csv)
    audio_start_time = pd.to_datetime(file["start_timestamp"].iloc[0])
    print(f"Audio start time: {audio_start_time} seconds")

    file_specs = check_and_decode_filenames([audiotrack, videotrack], min_num_files=2)
    with SyncDetector() as det:
        result = det.align(file_specs)

    audio_trim = result[0]["trim"]
    video_trim = result[1]["trim"]

    video_start_time = audio_start_time + timedelta(seconds=float(audio_trim - video_trim))

    return video_start_time


# Choose base acquisition folder and output folder via dialog
_root = tk.Tk()
_root.withdraw()

print("Select the base acquisition folder (containing midiaux, video, emg, mocap subfolders):")
base_folder = Path(filedialog.askdirectory(title="Select base acquisition folder"))
if not base_folder or not base_folder.is_dir():
    raise SystemExit("No base folder selected, exiting.")

aux_folder = base_folder / "midiaux"
vid_folder = base_folder / "video"
emg_folder = base_folder / "emg"
mocap_folder = base_folder / "mocap"

print("Select the output folder for aligned data:")
aligned_folder = Path(filedialog.askdirectory(title="Select output folder for aligned data"))
if not aligned_folder or not str(aligned_folder).strip():
    raise SystemExit("No output folder selected, exiting.")

_root.destroy()

# get video start time and save to csv
for subdir in sorted(aux_folder.iterdir()):
    if not subdir.is_dir():
        continue

    vid_subdir = vid_folder / subdir.name

    if (vid_subdir / "video_start_time.csv").exists():
        print(f"video_start_time.csv gia presente in {vid_subdir}, skipping")
        continue

    aux_csv = next(subdir.glob("*audio.csv"), None)
    aux_wav = next(subdir.glob("*.wav"), None)
    vid_mp4 = next(vid_subdir.glob("*.mp4"), None)

    if not all([aux_csv, aux_wav, vid_mp4]):
        print(f"File mancanti in {subdir.name}, skipping")
        continue

    vst = get_video_start_time(str(aux_csv), str(aux_wav), str(vid_mp4))
    print(f"{subdir.name} -> video start time: {vst}")

    out_csv = vid_subdir / "video_start_time.csv"
    pd.DataFrame([{"video_start_time": vst}]).to_csv(out_csv, index=False)


detail_rows = []
summary_rows = []
skipped_rows = []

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
    vid_csv = vid_subdir / "video_start_time.csv"
    mocap_csv = next(mocap_subdir.glob("*.csv"), None)
    emg_csv = next(emg_subdir.glob("*.csv"), None)

    if not all([midi, midi_csv, aux_csv, aux_wav, vid_mp4, vid_csv, mocap_csv, emg_csv]):
        msg = f"File mancanti in {subdir.name}, skipping"
        print(msg)
        skipped_rows.append({"take": subdir.name, "reason": msg})
        continue

    try:
        midi_zero_time, midi_start_time, midi_end_time = get_midi_note_bounds_from_csv(midi_csv)

        file = pd.read_csv(aux_csv)
        audio_start_time = to_naive_timestamp(file["start_timestamp"].iloc[0])

        file = pd.read_csv(vid_csv)
        video_start_time = to_naive_timestamp(file["video_start_time"].iloc[0])

        file = pd.read_csv(mocap_csv, header=None, nrows=1)
        mocap_start_time = to_naive_timestamp(
            pd.to_datetime(file.iloc[0, 11], format="%Y-%m-%d %I.%M.%S.%f %p")
        )

        file = pd.read_csv(emg_csv, sep=";", encoding="utf-8-sig")
        emg_start_time = to_naive_timestamp(file["TIMESTAMP"].iloc[0].strip())

        common_st = midi_start_time - timedelta(seconds=1)
        common_et = midi_end_time + timedelta(seconds=1)
        target_dur_sec = (common_et - common_st).total_seconds()
        target_dur_ms = target_dur_sec * 1000.0

        out_subdir = aligned_folder / subdir.name
        out_subdir.mkdir(parents=True, exist_ok=True)

        emg_df = pd.read_csv(emg_csv, sep=";", encoding="utf-8-sig")
        emg_ss_idx = round((common_st - emg_start_time).total_seconds() * EMG_SR)
        emg_et_idx = round((common_et - emg_start_time).total_seconds() * EMG_SR)

        if emg_ss_idx >= 0:
            emg_cut = emg_df.iloc[emg_ss_idx:emg_et_idx].copy().reset_index(drop=True)
        else:
            pad_rows = -emg_ss_idx
            padding = pd.DataFrame(float("nan"), index=range(pad_rows), columns=emg_df.columns)
            emg_cut = pd.concat([padding, emg_df.iloc[0:emg_et_idx]], ignore_index=True)

        if len(emg_cut) > 0 and "TIMESTAMP" in emg_cut.columns:
            emg_cut.loc[0, "TIMESTAMP"] = str(common_st)

        emg_cut.to_csv(out_subdir / emg_csv.name, index=False)
        print(f"{subdir.name} -> EMG cut: {len(emg_cut)} samples ({len(emg_cut) / EMG_SR:.2f}s)")

        with open(mocap_csv, "r") as f:
            mocap_meta_lines = [next(f) for _ in range(6)]
        mocap_df = pd.read_csv(mocap_csv, skiprows=6, low_memory=False)

        mocap_ss_sec = (common_st - mocap_start_time).total_seconds()
        mocap_et_sec = (common_et - mocap_start_time).total_seconds()

        if mocap_ss_sec >= 0:
            mocap_cut = mocap_df[
                (mocap_df["Time (Seconds)"] >= mocap_ss_sec) & (mocap_df["Time (Seconds)"] <= mocap_et_sec)
            ].copy().reset_index(drop=True)
        else:
            pad_frames = round(-mocap_ss_sec * MOCAP_FPS)
            padding = pd.DataFrame(float("nan"), index=range(pad_frames), columns=mocap_df.columns)
            mocap_end = mocap_df[mocap_df["Time (Seconds)"] <= mocap_et_sec].copy()
            mocap_cut = pd.concat([padding, mocap_end], ignore_index=True)

        out_mocap = out_subdir / mocap_csv.name
        with open(out_mocap, "w", newline="") as f:
            f.writelines(mocap_meta_lines)
        mocap_cut.to_csv(out_mocap, mode="a", index=False)
        print(f"{subdir.name} -> mocap cut: {len(mocap_cut)} frames ({len(mocap_cut) / MOCAP_FPS:.2f}s)")

        audio_ss = (common_st - audio_start_time).total_seconds()
        audio_to = (common_et - audio_start_time).total_seconds()
        out_audio = str(out_subdir / aux_wav.name)
        if audio_ss >= 0:
            subprocess.run(
                [
                    "ffmpeg", "-y",
                    "-i", str(aux_wav),
                    "-ss", str(audio_ss), "-to", str(audio_to),
                    out_audio,
                ],
                check=True,
            )
        else:
            pad_ms = round(-audio_ss * 1000)
            total_dur = (common_et - common_st).total_seconds()
            subprocess.run(
                [
                    "ffmpeg", "-y",
                    "-i", str(aux_wav), "-to", str(audio_to),
                    "-af", f"adelay={pad_ms}:all=1,atrim=duration={total_dur}",
                    out_audio,
                ],
                check=True,
            )
        print(f"{subdir.name} -> audio: {audio_ss:.3f}s - {audio_to:.3f}s")

        video_ss = (common_st - video_start_time).total_seconds()
        video_to = (common_et - video_start_time).total_seconds()
        out_video = str(out_subdir / vid_mp4.name)
        if video_ss >= 0:
            subprocess.run(
                [
                    "ffmpeg", "-y",
                    "-i", str(vid_mp4),
                    "-ss", str(video_ss), "-to", str(video_to),
                    out_video,
                ],
                check=True,
            )
        else:
            pad_dur = -video_ss
            total_dur = (common_et - common_st).total_seconds()
            subprocess.run(
                [
                    "ffmpeg", "-y",
                    "-i", str(vid_mp4), "-to", str(video_to),
                    "-vf", f"tpad=start_duration={pad_dur}:start_mode=black",
                    "-af", f"adelay={round(pad_dur * 1000)}:all=1,atrim=duration={total_dur}",
                    out_video,
                ],
                check=True,
            )
        print(f"{subdir.name} -> video: {video_ss:.3f}s - {video_to:.3f}s")

        midi_out = out_subdir / midi.name
        midi_stats = trim_midi_to_window(midi, midi_out)
        print(f"{subdir.name} -> midi trimmed")

        with wave.open(out_audio, "rb") as wav_file:
            audio_samples = wav_file.getnframes()
        audio_duration_ms = ffprobe_duration_seconds(out_audio) * 1000.0

        video_frames = ffprobe_video_frame_count(out_video)
        video_duration_ms = ffprobe_duration_seconds(out_video) * 1000.0

        emg_samples = len(emg_cut)
        emg_duration_ms = (emg_samples / EMG_SR) * 1000.0

        mocap_frames = len(mocap_cut)
        mocap_duration_ms = (mocap_frames / MOCAP_FPS) * 1000.0

        midi_duration_ms = midi_stats["actual_duration_sec"] * 1000.0

        pass_audio = add_report_row(
            detail_rows, subdir.name, "audio", target_dur_ms, audio_duration_ms, audio_samples, AUDIO_SR
        )
        pass_video = add_report_row(
            detail_rows, subdir.name, "video", target_dur_ms, video_duration_ms, video_frames, VIDEO_FPS
        )
        pass_emg = add_report_row(
            detail_rows, subdir.name, "emg", target_dur_ms, emg_duration_ms, emg_samples, EMG_SR
        )
        pass_mocap = add_report_row(
            detail_rows, subdir.name, "mocap", target_dur_ms, mocap_duration_ms, mocap_frames, MOCAP_FPS
        )
        pass_midi = add_report_row(
            detail_rows, subdir.name, "midi", target_dur_ms, midi_duration_ms, None, None
        )

        take_pass = all([pass_audio, pass_video, pass_emg, pass_mocap, pass_midi])
        summary_rows.append(
            {
                "take": subdir.name,
                "common_start": str(common_st),
                "common_end": str(common_et),
                "target_ms": round(target_dur_ms, 3),
                "audio_ms": round(audio_duration_ms, 3),
                "video_ms": round(video_duration_ms, 3),
                "emg_ms": round(emg_duration_ms, 3),
                "mocap_ms": round(mocap_duration_ms, 3),
                "midi_ms": round(midi_duration_ms, 3),
                "pass": take_pass,
            }
        )

        print(f"{subdir.name} -> PASS: {take_pass}")

    except Exception as exc:
        err_msg = f"{subdir.name} failed: {exc}"
        print(err_msg)
        skipped_rows.append({"take": subdir.name, "reason": str(exc)})
        continue

report_path = aligned_folder / "alignment_report.xlsx"
with pd.ExcelWriter(report_path) as writer:
    if summary_rows:
        pd.DataFrame(summary_rows).to_excel(writer, sheet_name="Summary", index=False)
    if detail_rows:
        pd.DataFrame(detail_rows).to_excel(writer, sheet_name="Details", index=False)
    if skipped_rows:
        pd.DataFrame(skipped_rows).to_excel(writer, sheet_name="Skipped", index=False)

print(f"Saved final report: {report_path}")
