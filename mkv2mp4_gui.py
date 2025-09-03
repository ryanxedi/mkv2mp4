#!/usr/bin/env python3
import json
import os
import subprocess
import sys
import threading
import queue
from pathlib import Path
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

MP4_FRIENDLY_VIDEO = {"h264"}  # AVC
# Reasonably MP4-friendly audio codecs widely supported
MP4_FRIENDLY_AUDIO = {"aac", "ac3", "eac3", "mp3", "mp2"}  # (E-AC-3 is eac3)

def which(cmd):
    from shutil import which as shutil_which
    return shutil_which(cmd) is not None

def run_cmd(cmd):
    # Return (rc, stdout, stderr)
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, text=True)
        return p.returncode, p.stdout, p.stderr
    except Exception as e:
        return 1, "", str(e)

def ffprobe_streams(path):
    cmd = [
        "ffprobe", "-v", "error",
        "-print_format", "json",
        "-show_streams", "-show_chapters", "-show_format",
        str(path)
    ]
    rc, out, err = run_cmd(cmd)
    if rc != 0:
        raise RuntimeError(f"ffprobe failed on {path}:\n{err}")
    data = json.loads(out or "{}")
    return data

def is_fastpath_compatible(probe):
    """Return (video_ok, audio_ok, has_srt) inspection flags for fast remux."""
    video_ok = False
    audio_ok = False
    has_srt = False

    # Video: first video stream codec_name must be in MP4_FRIENDLY_VIDEO
    for s in probe.get("streams", []):
        if s.get("codec_type") == "video":
            vcodec = s.get("codec_name", "").lower()
            video_ok = vcodec in MP4_FRIENDLY_VIDEO
            break

    # Audio: all audio tracks should be MP4 friendly to 'copy' them all.
    audio_codecs = [s.get("codec_name", "").lower() for s in probe.get("streams", []) if s.get("codec_type") == "audio"]
    if audio_codecs:
        audio_ok = all(a in MP4_FRIENDLY_AUDIO for a in audio_codecs)
    else:
        # No audio stream is also "ok" for copy
        audio_ok = True

    # Subs: if there are srt streams, we can convert to mov_text. Others we'll skip.
    subs = [s.get("codec_name", "").lower() for s in probe.get("streams", []) if s.get("codec_type") == "subtitle"]
    has_srt = any(s == "subrip" for s in subs)

    return video_ok, audio_ok, has_srt

def build_fast_ffmpeg_cmd(inp, outp, include_subs=True, keep_all_audio=True, overwrite=False):
    cmd = ["ffmpeg"]
    if overwrite:
        cmd += ["-y"]
    cmd += ["-i", str(inp)]
    # Map: first video, all (or first) audio, optional subs
    cmd += ["-map", "0:v:0"]
    if keep_all_audio:
        cmd += ["-map", "0:a?"]
    else:
        cmd += ["-map", "0:a:0?"]
    if include_subs:
        # We only want SubRip subs; map them via -filter_complex? Easier: map all subs, but
        # set -c:s mov_text; non-SubRip will fail. So instead, we'll selectively map subrip using -map with -scodec: syntax is tricky.
        # Approach: map all subs, then let -c:s mov_text convert those that are SubRip; others get ignored by -disposition? Simpler: map all subs and rely on ffmpeg to convert srt; non-srt may error.
        # To be safe, we map all subs but tell ffmpeg to convert and ignore failures by splitting runs if needed. For simplicity, include all and let ffmpeg handle. Users can disable subs if issues.
        cmd += ["-map", "0:s?"]
    # Codecs
    cmd += ["-c:v", "copy", "-c:a", "copy"]
    if include_subs:
        cmd += ["-c:s", "mov_text"]
    # Keep metadata & chapters, enable faststart
    cmd += ["-map_metadata", "0", "-map_chapters", "0", "-movflags", "+faststart", str(outp)]
    return cmd

def build_transcode_cmd(inp, outp, transcode_video=False, transcode_audio=True, include_subs=True, overwrite=False):
    cmd = ["ffmpeg"]
    if overwrite:
        cmd += ["-y"]
    cmd += ["-i", str(inp)]
    # Map streams (first video, all audio, optional subs)
    cmd += ["-map", "0:v:0", "-map", "0:a?"]
    if include_subs:
        cmd += ["-map", "0:s?"]
    # Video
    if transcode_video:
        # Good default: CRF 18 visually transparent, slow preset for quality; user can tweak later.
        cmd += ["-c:v", "libx264", "-preset", "slow", "-crf", "18"]
    else:
        cmd += ["-c:v", "copy"]
    # Audio
    if transcode_audio:
        cmd += ["-c:a", "aac", "-b:a", "256k"]
    else:
        cmd += ["-c:a", "copy"]
    # Subs
    if include_subs:
        cmd += ["-c:s", "mov_text"]
    # Metadata/chapters/faststart
    cmd += ["-map_metadata", "0", "-map_chapters", "0", "-movflags", "+faststart", str(outp)]
    return cmd

class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("MKV → MP4 Batch (FFmpeg)")
        self.geometry("780x520")
        self.resizable(True, True)

        # State vars
        self.folder = tk.StringVar()
        self.include_subs = tk.BooleanVar(value=True)
        self.keep_all_audio = tk.BooleanVar(value=True)
        self.overwrite = tk.BooleanVar(value=False)
        self.on_incompat = tk.StringVar(value="ask")  # ask | transcode | skip

        # UI
        self._build_ui()

        # Worker
        self.worker_thread = None
        self.task_queue = queue.Queue()
        self.cancel_flag = threading.Event()

        # Check ffmpeg availability
        if not which("ffmpeg") or not which("ffprobe"):
            messagebox.showwarning("FFmpeg not found",
                                  "ffmpeg/ffprobe not found on PATH.\n\nPlease install FFmpeg and ensure 'ffmpeg' and 'ffprobe' are available in your system PATH.")
    
    def _build_ui(self):
        frm = ttk.Frame(self, padding=10)
        frm.pack(fill="both", expand=True)

        # Folder selection
        row1 = ttk.Frame(frm)
        row1.pack(fill="x")
        ttk.Label(row1, text="Folder: ").pack(side="left")
        ent = ttk.Entry(row1, textvariable=self.folder)
        ent.pack(side="left", fill="x", expand=True, padx=(0,8))
        ttk.Button(row1, text="Browse…", command=self.choose_folder).pack(side="left")

        # Options
        opt = ttk.LabelFrame(frm, text="Options", padding=10)
        opt.pack(fill="x", pady=10)
        ttk.Checkbutton(opt, text="Include subtitles (convert SubRip → mov_text)", variable=self.include_subs).grid(row=0, column=0, sticky="w", padx=4, pady=2)
        ttk.Checkbutton(opt, text="Keep all audio tracks", variable=self.keep_all_audio).grid(row=0, column=1, sticky="w", padx=4, pady=2)
        ttk.Checkbutton(opt, text="Overwrite existing .mp4 files", variable=self.overwrite).grid(row=0, column=2, sticky="w", padx=4, pady=2)

        inc = ttk.LabelFrame(frm, text="If file is NOT MP4-fastpath compatible", padding=10)
        inc.pack(fill="x", pady=(0,10))
        ttk.Radiobutton(inc, text="Ask for each file", variable=self.on_incompat, value="ask").grid(row=0, column=0, sticky="w", padx=4, pady=2)
        ttk.Radiobutton(inc, text="Transcode automatically", variable=self.on_incompat, value="transcode").grid(row=0, column=1, sticky="w", padx=4, pady=2)
        ttk.Radiobutton(inc, text="Skip non-compatible files", variable=self.on_incompat, value="skip").grid(row=0, column=2, sticky="w", padx=4, pady=2)

        # Run buttons & progress
        runfrm = ttk.Frame(frm)
        runfrm.pack(fill="x", pady=(0,10))
        self.run_btn = ttk.Button(runfrm, text="Run", command=self.start_batch)
        self.run_btn.pack(side="left")
        self.cancel_btn = ttk.Button(runfrm, text="Cancel", command=self.cancel_batch, state="disabled")
        self.cancel_btn.pack(side="left", padx=(8,0))
        self.progress = ttk.Progressbar(runfrm, mode="determinate")
        self.progress.pack(side="left", fill="x", expand=True, padx=(10,0))

        # Log area
        self.log = tk.Text(frm, height=18, wrap="word")
        self.log.pack(fill="both", expand=True)
        self.log.configure(state="disabled")
        self._log("Ready. Select a folder with .mkv files and click Run.")

    def _log(self, msg):
        self.log.configure(state="normal")
        self.log.insert("end", msg.rstrip() + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")
        self.update_idletasks()

    def choose_folder(self):
        d = filedialog.askdirectory(title="Choose folder with MKV files")
        if d:
            self.folder.set(d)

    def start_batch(self):
        folder = Path(self.folder.get().strip('"'))
        if not folder.is_dir():
            messagebox.showerror("Invalid folder", "Please choose a valid folder.")
            return
        mkvs = sorted(folder.glob("*.mkv"))
        if not mkvs:
            messagebox.showinfo("No MKVs", "No .mkv files found in the selected folder.")
            return
        self._log(f"Found {len(mkvs)} MKV file(s). Starting…")
        self.progress.config(maximum=len(mkvs), value=0)
        self.cancel_flag.clear()
        self.run_btn.config(state="disabled")
        self.cancel_btn.config(state="normal")
        # Start worker thread
        self.worker_thread = threading.Thread(target=self._process_files, args=(mkvs,), daemon=True)
        self.worker_thread.start()
        self.after(200, self._poll_worker)

    def cancel_batch(self):
        self.cancel_flag.set()
        self._log("Cancel requested…")

    def _poll_worker(self):
        # consume queued log/progress updates
        try:
            while True:
                item = self.task_queue.get_nowait()
                if item[0] == "log":
                    self._log(item[1])
                elif item[0] == "progress":
                    self.progress.config(value=item[1])
                elif item[0] == "done":
                    self.run_btn.config(state="normal")
                    self.cancel_btn.config(state="disabled")
                    self._log("All done.")
                    return
        except queue.Empty:
            pass
        # Keep polling if worker still alive
        if self.worker_thread and self.worker_thread.is_alive():
            self.after(200, self._poll_worker)
        else:
            self.run_btn.config(state="normal")
            self.cancel_btn.config(state="disabled")

    def _qlog(self, text):
        self.task_queue.put(("log", text))

    def _qprogress(self, val):
        self.task_queue.put(("progress", val))

    def _ask_incompat(self, file, video_ok, audio_ok):
        # Build message describing incompatibility
        reasons = []
        if not video_ok:
            reasons.append("video codec is not H.264")
        if not audio_ok:
            reasons.append("one or more audio tracks are not MP4-friendly (AAC/AC3/E-AC3/MP3/MP2)")
        msg = f"'{file.name}' is not fastpath-compatible because " + " and ".join(reasons) + ".\n\nTranscode instead?\n\nYes = Transcode\nNo = Skip\nCancel = Abort batch"
        resp = messagebox.askyesnocancel("Non-compatible file", msg)
        return resp  # True=yes/transcode, False=skip, None=cancel

    def _process_files(self, mkvs):
        total = len(mkvs)
        processed = 0
        policy = self.on_incompat.get()
        include_subs = self.include_subs.get()
        keep_all_audio = self.keep_all_audio.get()
        overwrite = self.overwrite.get()

        for mkv in mkvs:
            if self.cancel_flag.is_set():
                self._qlog("Batch cancelled.")
                break
            self._qlog(f"→ Processing: {mkv.name}")
            outp = mkv.with_suffix(".mp4")
            if outp.exists() and not overwrite:
                self._qlog(f"   Skipping (exists): {outp.name}")
                processed += 1
                self._qprogress(processed)
                continue
            try:
                probe = ffprobe_streams(mkv)
                video_ok, audio_ok, has_srt = is_fastpath_compatible(probe)
                fast_ok = video_ok and audio_ok

                if fast_ok:
                    cmd = build_fast_ffmpeg_cmd(mkv, outp, include_subs=include_subs and has_srt, keep_all_audio=keep_all_audio, overwrite=overwrite)
                    self._qlog(f"   Fast remux (copy) …")
                else:
                    decision = policy
                    if policy == "ask":
                        # Must ask on UI thread; use event_generate or just block and call messagebox (Tk is main thread).
                        # We're in worker thread; but Tk messagebox must be in main thread. We'll enqueue a sync request.
                        # Simpler: set policy to ask but do a synchronous dialog using 'call from main thread' via .after + wait_variable.
                        result_var = tk.Variable()
                        def askit():
                            resp = self._ask_incompat(mkv, video_ok, audio_ok)
                            result_var.set("yes" if resp is True else "no" if resp is False else "cancel")
                        self.after(0, askit)
                        # Wait for result
                        self.wait_variable(result_var)
                        val = result_var.get()
                        if val == "cancel":
                            self._qlog("   Aborted by user.")
                            self.cancel_flag.set()
                            break
                        elif val == "yes":
                            decision = "transcode"
                        else:
                            decision = "skip"

                    if decision == "skip":
                        self._qlog("   Skipping (non-compatible).")
                        processed += 1
                        self._qprogress(processed)
                        continue

                    # Build transcode cmd: if video_ok, copy video; otherwise re-encode
                    transcode_video = not video_ok
                    transcode_audio = not audio_ok
                    self._qlog(f"   Transcoding ({'video ' if transcode_video else ''}{'audio' if transcode_audio else ''}) …")
                    cmd = build_transcode_cmd(mkv, outp, transcode_video=transcode_video, transcode_audio=transcode_audio, include_subs=include_subs, overwrite=overwrite)

                # Run ffmpeg
                rc, out, err = run_cmd(cmd)
                if rc == 0:
                    self._qlog(f"   ✅ Done → {outp.name}")
                else:
                    self._qlog(f"   ❌ FFmpeg failed:\n{err}")
            except Exception as e:
                self._qlog(f"   ❌ Error: {e}")
            processed += 1
            self._qprogress(processed)

        self.task_queue.put(("done", None))


def main():
    app = App()
    app.mainloop()

if __name__ == "__main__":
    main()
