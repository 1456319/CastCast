// synchronization-map: section=web-client; role=playback-language-settings; boundaries=api-contract,config-state; doc=docs/SYNCHRONIZATION_MAP.md
import { useState } from "react";
import { daemon, type PlaybackLanguages } from "../lib/daemon";

export function PlaybackLanguageSettings({ value, onSaved }: {
  value: PlaybackLanguages;
  onSaved: (next: PlaybackLanguages) => void;
}) {
  const [audio, setAudio] = useState(value.audio);
  const [subtitles, setSubtitles] = useState(value.subtitles);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const options = Object.entries(value.choices)
    .sort((a, b) => a[1].localeCompare(b[1]))
    .map(([code, name]) => <option key={code} value={code}>{name}</option>);
  const changed = audio !== value.audio || subtitles !== value.subtitles;

  async function save() {
    setSaving(true);
    setError("");
    try {
      onSaved(await daemon.setLanguages(audio, subtitles));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not save playback languages.");
    } finally {
      setSaving(false);
    }
  }

  return (
    <section className="space-y-2 rounded border border-emerald-500/20 bg-black/40 p-3 text-sm">
      <h2 className="font-semibold">Playback languages</h2>
      <div className="grid grid-cols-2 gap-3">
        <label>Audio
          <select className="mt-1 w-full rounded border border-emerald-500/30 bg-black p-2"
            value={audio} disabled={saving} onChange={(e) => setAudio(e.target.value)}>
            {options}
          </select>
        </label>
        <label>Subtitles
          <select className="mt-1 w-full rounded border border-emerald-500/30 bg-black p-2"
            value={subtitles} disabled={saving} onChange={(e) => setSubtitles(e.target.value)}>
            {options}
          </select>
        </label>
      </div>
      <p className="text-xs text-emerald-200/80">
        Applies to the next Prime Video or local cast. If the audio is unavailable,
        CastCast tries English, then an available track. Current playback continues.
      </p>
      {changed && (
        <button type="button" className="rounded border border-emerald-500/40 px-3 py-2 disabled:opacity-50"
          disabled={saving} onClick={save}>
          {saving ? "Saving…" : "Save for next cast"}
        </button>
      )}
      {error && <p role="alert" className="text-amber-300">{error}</p>}
    </section>
  );
}
