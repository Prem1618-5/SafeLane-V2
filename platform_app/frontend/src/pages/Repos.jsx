import React, { useState, useEffect } from 'react';
import { Link } from 'react-router-dom';
import { api } from '../api';
import { useAuth } from '../auth';
import { Shield, Github, RefreshCw, AlertCircle, Database } from 'lucide-react';
import SafetyBadge from '../components/SafetyBadge';
import { motion, AnimatePresence } from 'framer-motion';

// A check that the branch does not require is only advice, so say which one this is.
export function GateLabel({ status }) {
  if (!status) return <span className="text-xs font-medium text-slate-400">No pull request checked yet</span>;
  const required = status === 'required';
  return (
    <span className={`text-xs font-semibold ${required ? 'text-emerald-700' : 'text-amber-700'}`}>
      {required ? 'Blocks merging' : `Cannot block merging: ${status}`}
    </span>
  );
}

export default function Repos() {
  const [repos, setRepos] = useState([]);
  const [installUrl, setInstallUrl] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

  const { login } = useAuth();

  useEffect(() => {
    Promise.all([api.getDashboardRepos(), api.getGithubApp()])
      .then(([list, app]) => {
        setRepos(list);
        setInstallUrl(app.install_url);
      })
      .catch((err) => setError(err.isAuthError ? 'Your GitHub session has expired. Please re-authenticate.' : err.message))
      .finally(() => setLoading(false));
  }, []);

  if (loading) return <div className="flex justify-center p-10 mt-20"><RefreshCw className="w-8 h-8 animate-spin text-blue-500" /></div>;
  if (error) {
    if (error.includes("session has expired")) {
      return (
        <div className="text-red-500 p-4 bg-red-50 rounded-lg flex flex-col items-start gap-4 border border-red-200">
          <div className="flex gap-2"><AlertCircle /> {error}</div>
          <button onClick={login} className="px-4 py-2 bg-blue-600 text-white rounded hover:bg-blue-700">
            Re-authenticate with GitHub
          </button>
        </div>
      );
    }
    return <div className="text-red-500 p-4 bg-red-50 rounded-lg flex gap-2 border border-red-200"><AlertCircle /> {error}</div>;
  }

  return (
    <motion.div 
      initial={{ opacity: 0, y: 15 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ duration: 0.3, ease: 'easeOut' }}
      className="space-y-10 max-w-5xl mx-auto pb-10"
    >
      <div>
        <div className="mb-6 flex flex-wrap items-start justify-between gap-4">
          <div>
            <h1 className="text-2xl font-bold text-slate-800 mb-2">Repositories</h1>
            <p className="text-slate-500 font-medium">SafeLane checks every pull request in these repositories.</p>
          </div>
          {installUrl && repos.length > 0 && (
            <a href={installUrl} className="inline-flex items-center gap-2 rounded-lg border border-slate-200 bg-white px-4 py-2 text-sm font-bold text-slate-700 shadow-sm hover:border-blue-200 hover:bg-blue-50 hover:text-blue-700">
              <Github className="h-4 w-4" aria-hidden="true" /> Add or remove repositories
            </a>
          )}
        </div>
        
        {repos.length === 0 ? (
          <motion.div 
            initial={{ opacity: 0, scale: 0.95 }}
            animate={{ opacity: 1, scale: 1 }}
            className="bg-white border border-slate-200 border-dashed rounded-xl p-10 text-center flex flex-col items-center"
          >
            <Database className="w-12 h-12 text-slate-300 mb-3" />
            <h2 className="text-lg font-medium text-slate-700">No repositories yet</h2>
            <p className="mt-1 max-w-md text-slate-500">
              {installUrl
                ? 'Install the SafeLane GitHub App and choose which repositories it may check. You can change this at any time.'
                : 'This server has no GitHub App yet. Its owner can create one with: python -m platform_app.setup_github_app'}
            </p>
            {installUrl && (
              <a href={installUrl} className="mt-5 inline-flex items-center gap-2 rounded-lg bg-blue-600 px-4 py-2 font-semibold text-white hover:bg-blue-700">
                <Github className="h-4 w-4" aria-hidden="true" /> Install on GitHub
              </a>
            )}
          </motion.div>
        ) : (
          <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-5">
            <AnimatePresence>
              {repos.map((repo, idx) => (
                <motion.div
                  key={repo.id}
                  layout
                  initial={{ opacity: 0, scale: 0.95 }}
                  animate={{ opacity: 1, scale: 1 }}
                  transition={{ delay: idx * 0.05 }}
                  whileHover={{ y: -4 }}
                  className="bg-white rounded-xl border border-slate-200 shadow-sm hover:shadow-md transition-shadow flex flex-col relative overflow-hidden"
                >
                  <Link to={`/repos/${repo.id}`} className="p-5 flex flex-col h-full z-10">
                    <div className="flex items-start justify-between mb-4">
                      <div className="flex items-center gap-3 text-slate-800 font-semibold truncate">
                        <div className="bg-blue-50 p-2 rounded-lg border border-blue-100">
                          <Shield className="w-5 h-5 text-blue-600 shrink-0" />
                        </div>
                        <span className="truncate tracking-tight" title={repo.full_name}>{repo.repo}</span>
                      </div>
                      {repo.latest_decision && <SafetyBadge status={repo.latest_decision} />}
                    </div>
                    
                    <div className="mt-auto pt-5 flex items-end justify-between border-t border-slate-100">
                      <div>
                        <div className="text-[10px] uppercase font-bold tracking-widest text-slate-400 mb-1">SAFETY SCORE</div>
                        <div className="text-2xl font-black text-slate-800">{repo.latest_score !== null ? repo.latest_score : '--'}</div>
                      </div>
                      <GateLabel status={repo.gate_status} />
                    </div>
                  </Link>
                </motion.div>
              ))}
            </AnimatePresence>
          </div>
        )}
      </div>
    </motion.div>
  );
}
