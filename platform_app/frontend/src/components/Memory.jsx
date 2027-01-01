import React, { useState, useEffect } from 'react';
import { api } from '../api';

/** Tests that proved a fix. They are replayed on every change, in the version that proved it. */
export default function Memory({ repoId }) {
  const [entries, setEntries] = useState(null);
  const [confirming, setConfirming] = useState(null);
  const [error, setError] = useState(null);

  useEffect(() => {
    api.getMemory(repoId).then(setEntries).catch((err) => setError(err.message));
  }, [repoId]);

  const retire = async (entry) => {
    setError(null);
    try {
      await api.retireMemory(repoId, entry.id);
      setEntries((list) => list.filter((e) => e.id !== entry.id));
    } catch (err) {
      setError(err.message);
    }
    setConfirming(null);
  };

  return (
    <section className="rounded-xl border border-slate-200 bg-white p-6 shadow-sm" aria-labelledby="memory-heading">
      <h2 id="memory-heading" className="text-lg font-semibold text-slate-800">Fixed bugs it remembers</h2>
      <p className="mt-1 text-sm text-slate-500">
        Each of these tests failed before a fix and passed with it. SafeLane replays that exact version on every change, even if the test was edited or deleted.
      </p>
      {error && <p role="alert" className="mt-3 rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-700">{error}</p>}
      {entries?.length === 0 && (
        <p className="mt-4 text-sm text-slate-600">Nothing yet. Merge a fix together with a test that fails without it, and it appears here.</p>
      )}
      {entries?.length > 0 && (
        <ul className="mt-4 divide-y divide-slate-100">
          {entries.map((entry) => (
            <li key={entry.id} className="flex flex-wrap items-center justify-between gap-3 py-3">
              <div className="min-w-0">
                <p className="font-medium text-slate-800">{entry.note || 'Unnamed fix'} <span className="font-normal text-slate-500">from PR #{entry.pr_number}</span></p>
                <p className="break-all font-mono text-sm text-slate-600">{entry.test}</p>
              </div>
              {confirming === entry.id ? (
                <span className="flex items-center gap-2 text-sm">
                  <button onClick={() => retire(entry)} className="rounded-lg bg-red-600 px-3 py-1.5 font-semibold text-white hover:bg-red-700">Stop checking this</button>
                  <button onClick={() => setConfirming(null)} className="rounded-lg px-3 py-1.5 font-semibold text-slate-600 hover:bg-slate-100">Keep it</button>
                </span>
              ) : (
                <button onClick={() => setConfirming(entry.id)} aria-label={`Retire ${entry.test}`} className="rounded-lg border border-slate-200 px-3 py-1.5 text-sm font-semibold text-slate-600 hover:bg-slate-50">Retire</button>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
