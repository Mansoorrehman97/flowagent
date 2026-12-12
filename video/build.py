"""Build the FlowAgent submission video (1920x1080, H.264/AAC, < 3 min) from video/shots + Windows narration."""
import json, os, subprocess, sys, wave
import numpy as np
from PIL import Image, ImageDraw, ImageFont
import imageio_ffmpeg

HERE = os.path.dirname(os.path.abspath(__file__))
SHOTS, TMP = os.path.join(HERE, "shots"), os.path.join(HERE, "build")
os.makedirs(TMP, exist_ok=True)
OUT = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.dirname(HERE)), "FlowAgent-Demo-Video.mp4")
W, H, SR = 1920, 1080, 22050
META = json.load(open(os.path.join(SHOTS, "meta.json")))
ST = META["_stats"]
F = lambda n, s: ImageFont.truetype(os.path.join(r"C:\Windows\Fonts", n), s)
BG, BLUE, GREEN, AMBER, VIOLET, INK, MUTED, PANEL = (15, 20, 32), (76, 141, 255), (47, 191, 113), (242, 169, 59), (155, 123, 255), (230, 235, 245), (141, 153, 179), (30, 39, 57)
auto = ST["decisions"]["auto_approved"] + ST["decisions"]["archived"] + ST["decisions"]["duplicate"]
RATE = round(100 * auto / ST["done"])

SCENES = [
    dict(id="title", slide="title",
         say="Analysts who process company filings still copy numbers by hand, through six manual steps. FlowAgent automates that entire workflow with a team of Gemini agents, and asks a human only when it truly has to."),
    dict(id="arch", slide="arch",
         say="Every filing flows through nine stages: intake, classify, split entities, extract, transform, validate, de-duplicate, system entry, and approval routing. Gemini does the reading. Deterministic tools do the maths: unit and currency conversion, period rules, and history checks, so every number can be audited."),
    dict(id="run", shots=["A_empty"] + sorted(k for k in META if k.startswith("B_run")) + ["C_kpis"], title="Live app · 12 mining filings, end to end",
         note="ps13-flowagent.vercel.app",
         say=f"This is the live app. I send twelve sample filings. The agents process all of them end to end in seconds, and {RATE} percent finish with no human touch."),
    dict(id="noise", shots=["D_noise"], title="Agentic routing · noise never becomes a job", note="Board minutes and AGM calendars are archived automatically",
         say="Board minutes and meeting calendars are recognised as noise and archived. No analyst job is ever created."),
    dict(id="split", shots=["D_split"], title="Multi-entity filings · one track per company", note="Group annual report → separate copper and cobalt records",
         say="A group annual report is split into one track per subsidiary, so copper and cobalt land under the right company."),
    dict(id="selfcorr", shots=["D_selfcorr"], title="Self-correction loop", note="Validator rejects “PMC” → feedback → extractor fixes it on retry",
         say="The agents check their own work. Here the extractor returned company jargon, P M C. The validator rejected it, sent feedback, and the retry fixed it. Every value must also match a quote in the source, so hallucinated numbers are caught."),
    dict(id="convert", shots=["D_convert"], title="Deterministic transform tools", note="A$ → US$ · kt → t · periods normalised · every step in the audit trail",
         say="Australian dollars become US dollars and kilotonnes become tonnes, and each conversion is written to the audit trail."),
    dict(id="dup", shots=["D_dup"], title="Duplicate detection", note="A re-lodged report is caught before it enters the system of record",
         say="A re-lodged copy of an earlier report is caught as duplicate data."),
    dict(id="escalate", shots=["D_escalate"], title="Escalates only when it must", note="121 kt is 9.8× last quarter → human review queue",
         say="When something looks wrong, it escalates. Ridgeback reports a hundred and twenty one kilotonnes, ten times last quarter, which is probably a typo. So it goes to the review queue, not into the database."),
    dict(id="review", shots=["E_review", "E_approved"], title="Human in the loop · corrections are learned", note="Analyst fixes 121 kt → 12.1 kt and approves",
         say="The analyst fixes the value and approves. Corrections are stored, and terminology fixes become aliases the agents reuse on later filings."),
    dict(id="metrics", shots=["F_final"], title="Measured live", note=f"{RATE}% straight-through · noise filtered · self-corrections · analyst hours saved",
         say="Everything is measured live: the automation rate, noise filtered, self-corrections, throughput, and analyst hours saved against an eighteen minute manual baseline. Clean records export from the system of record."),
    dict(id="scale", slide="scale",
         say="It is built to scale. Stateless serverless functions on Vercel share one Neon Postgres database, and a locked queue hands each document to exactly one worker. Gemini responses are cached, with automatic model fallback. The same container runs on Google Cloud Run with Vertex AI, and each stage maps to Pub Sub, Workflows, and BigQuery for production."),
    dict(id="end", slide="end",
         say="What is new: agents that verify each other, ground every number in its source, and learn from analysts. FlowAgent. Try it live now."),
]


def tts():
    ps = ["Add-Type -AssemblyName System.Speech", "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer",
          "$s.SelectVoice('Microsoft Zira Desktop')", "$s.Rate = 1"]
    for sc in SCENES:
        p = os.path.join(TMP, sc["id"] + ".wav")
        ps += [f"$s.SetOutputToWaveFile('{p}')", "$s.Speak('" + sc["say"].replace("'", "''") + "')"]
    ps.append("$s.Dispose()")
    subprocess.run(["powershell", "-NoProfile", "-Command", "; ".join(ps)], check=True)


def wav(p):
    with wave.open(p) as w:
        sr, ch, n = w.getframerate(), w.getnchannels(), w.getnframes()
        a = np.frombuffer(w.readframes(n), dtype=np.int16).astype(np.float32)
    if ch == 2:
        a = a.reshape(-1, 2).mean(axis=1)
    if sr != SR:
        a = np.interp(np.linspace(0, len(a) - 1, int(len(a) * SR / sr)), np.arange(len(a)), a)
    return a


def text_center(d, y, s, font, fill=INK):
    w = d.textlength(s, font=font)
    d.text(((W - w) / 2, y), s, font=font, fill=fill)


def slide(kind):
    im = Image.new("RGB", (W, H), BG); d = ImageDraw.Draw(im)
    if kind == "title":
        text_center(d, 250, "S&P Global · PS-13 · BuilderSpace 2026", F("seguisb.ttf", 40), MUTED)
        text_center(d, 330, "FlowAgent", F("segoeuib.ttf", 150), INK)
        text_center(d, 540, "Agentic end-to-end workflow automation", F("seguisb.ttf", 58), BLUE)
        text_center(d, 620, "for high-volume document processing", F("seguisb.ttf", 58), BLUE)
        text_center(d, 790, "Gemini agents · self-correction · human-in-the-loop learning · audit trail", F("segoeui.ttf", 36), MUTED)
    elif kind == "arch":
        text_center(d, 70, "Architecture: a supervisor drives 9 stages", F("segoeuib.ttf", 64))
        stages = ["Intake", "Classify", "Split\nentities", "Extract", "Transform", "Validate", "Dedupe", "Entry", "Route"]
        kinds = ["t", "g", "g", "g", "t", "t", "t", "t", "t"]
        bw, gap, y0 = 176, 22, 330
        x0 = (W - (9 * bw + 8 * gap)) / 2
        for i, (s, k) in enumerate(zip(stages, kinds)):
            x = x0 + i * (bw + gap)
            col = VIOLET if k == "g" else BLUE
            d.rounded_rectangle([x, y0, x + bw, y0 + 130], 18, fill=PANEL, outline=col, width=4)
            d.multiline_text((x + bw / 2, y0 + 65), s, font=F("seguisb.ttf", 30), fill=INK, anchor="mm", align="center")
            if i < 8:
                d.text((x + bw + 2, y0 + 45), "›", font=F("segoeuib.ttf", 40), fill=MUTED)
        # self-correction loop arrow from Validate back to Extract
        xe, xv = x0 + 3 * (bw + gap) + bw / 2, x0 + 5 * (bw + gap) + bw / 2
        d.line([xv, y0 + 130, xv, y0 + 200, xe, y0 + 200, xe, y0 + 138], fill=AMBER, width=5)
        d.polygon([(xe - 12, y0 + 150), (xe + 12, y0 + 150), (xe, y0 + 132)], fill=AMBER)
        text_center(d, y0 + 210, "self-correction: validation feedback goes back to the extractor", F("seguisb.ttf", 30), AMBER)
        rows = [(VIOLET, "Gemini agents", "classify, find entities, extract with source quotes, OCR scanned PDFs"),
                (BLUE, "Deterministic tools", "units & FX, period rules, business rules, history checks, dedupe"),
                (GREEN, "Escalation", "only on low confidence, conflicts, implausible values → review queue"),
                (AMBER, "Learning", "analyst corrections → aliases + few-shot examples · full audit trail")]
        for i, (c, a, b) in enumerate(rows):
            y = 650 + i * 85
            d.rounded_rectangle([250, y + 10, 280, y + 40], 6, fill=c)
            d.text((310, y), a, font=F("segoeuib.ttf", 38), fill=INK)
            d.text((700, y + 4), b, font=F("segoeui.ttf", 34), fill=MUTED)
    elif kind == "scale":
        text_center(d, 70, "Built to scale", F("segoeuib.ttf", 72))
        cols = [("Today (live)", BLUE, ["Vercel serverless (stateless)", "Neon Postgres, shared state", "Queue: FOR UPDATE SKIP LOCKED", "Gemini cache + model fallback", "Graceful offline fallback"]),
                ("Google Cloud path", GREEN, ["Same container on Cloud Run", "Gemini via Vertex AI", "Pub/Sub topic per stage", "Cloud Workflows orchestration", "Firestore + BigQuery, Document AI"])]
        for i, (h, c, items) in enumerate(cols):
            x = 160 + i * 830
            d.rounded_rectangle([x, 220, x + 770, 900], 24, fill=PANEL, outline=c, width=4)
            d.text((x + 50, 260), h, font=F("segoeuib.ttf", 50), fill=c)
            for j, it in enumerate(items):
                d.text((x + 50, 380 + j * 100), "•  " + it, font=F("seguisb.ttf", 38), fill=INK)
        text_center(d, 950, "Measured: automation rate · throughput · error/escalation rate · time saved per document", F("segoeui.ttf", 34), MUTED)
    elif kind == "end":
        text_center(d, 220, "FlowAgent", F("segoeuib.ttf", 140), INK)
        text_center(d, 420, "Agents that verify each other, ground every number in its source,", F("seguisb.ttf", 44), BLUE)
        text_center(d, 480, "and learn from analysts.", F("seguisb.ttf", 44), BLUE)
        text_center(d, 640, "Live:  ps13-flowagent.vercel.app", F("segoeuib.ttf", 52), GREEN)
        text_center(d, 720, "Code:  github.com/Mansoorrehman97/flowagent", F("seguisb.ttf", 44), INK)
        text_center(d, 860, "Built with Gemini · FastAPI · Neon Postgres · Vercel / Cloud Run", F("segoeui.ttf", 34), MUTED)
    return im


def app_frame(name, title, note):
    im = Image.open(os.path.join(SHOTS, name + ".png")).convert("RGB").resize((W, H))
    ov = Image.new("RGBA", (W, H), (0, 0, 0, 0)); d = ImageDraw.Draw(ov)
    for x, y, w, h in META.get(name, []):
        d.rounded_rectangle([x, y, x + w, y + h], 14, outline=AMBER + (255,), width=6)
    d.rectangle([0, H - 120, W, H], fill=(8, 12, 22, 235))
    d.rectangle([0, H - 120, 14, H], fill=BLUE + (255,))
    d.text((50, H - 112), title, font=F("segoeuib.ttf", 46), fill=INK)
    d.text((50, H - 52), note, font=F("segoeui.ttf", 32), fill=MUTED)
    return Image.alpha_composite(im.convert("RGBA"), ov).convert("RGB")


def main():
    tts()
    lines, audio, total = [], [], 0.0
    for sc in SCENES:
        v = wav(os.path.join(TMP, sc["id"] + ".wav"))
        dur = len(v) / SR + 0.7
        audio.append(np.concatenate([np.zeros(int(0.25 * SR)), v, np.zeros(int((dur - len(v) / SR - 0.25) * SR))]))
        if "slide" in sc:
            frames = [slide(sc["slide"])]
            times = [dur]
        else:
            shots = sc["shots"]
            frames = [app_frame(n, sc["title"], sc["note"]) for n in shots]
            if sc["id"] == "run" and len(shots) > 2:  # quick flick through the live run, hold the end
                first, last = 2.2, max(dur * 0.45, 3)
                mid = (dur - first - last) / max(1, len(shots) - 2)
                times = [first] + [mid] * (len(shots) - 2) + [last]
            else:
                times = [dur / len(shots)] * len(shots)
        for k, (fr, t) in enumerate(zip(frames, times)):
            p = os.path.join(TMP, f"{sc['id']}_{k}.png"); fr.save(p)
            lines += [f"file '{p.replace(os.sep, '/')}'", f"duration {t:.3f}"]
        total += dur
        print(f"{sc['id']:9s} {dur:5.1f}s  (total {total:5.1f}s)")
    lines.append(lines[-2])  # concat demuxer needs the last file repeated
    open(os.path.join(TMP, "list.txt"), "w").write("\n".join(lines))
    a = np.concatenate(audio); a = (a / max(1, np.abs(a).max()) * 0.9 * 32767).astype(np.int16)
    with wave.open(os.path.join(TMP, "voice.wav"), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(SR); w.writeframes(a.tobytes())
    ff = imageio_ffmpeg.get_ffmpeg_exe()
    subprocess.run([ff, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", os.path.join(TMP, "list.txt"),
                    "-i", os.path.join(TMP, "voice.wav"), "-vf", "fps=25,format=yuv420p", "-c:v", "libx264",
                    "-preset", "medium", "-crf", "20", "-c:a", "aac", "-b:a", "160k", "-shortest", OUT], check=True)
    print("TOTAL", round(total, 1), "s ->", OUT)


if __name__ == "__main__":
    main()
