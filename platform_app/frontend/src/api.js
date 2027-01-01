const fetchWithCredentials = async (url, options = {}) => {
  return fetch(url, {
    ...options,
    credentials: 'include',
  });
};

export const api = {
  getGithubApp: async () => {
    const res = await fetchWithCredentials('/api/dashboard/app');
    return res.ok ? res.json() : { install_url: null };
  },

  getDashboardRepos: async () => {
    const res = await fetchWithCredentials('/api/dashboard/repos');
    if (!res.ok) {
      const err = new Error('Failed to fetch repositories');
      if (res.status === 401) err.isAuthError = true;
      throw err;
    }
    return res.json();
  },
  
  getRepoDashboard: async (id) => {
    const res = await fetchWithCredentials(`/api/dashboard/repos/${id}`);
    if (!res.ok) throw new Error('Failed to fetch repo details');
    return res.json();
  },
  
  getPRDetail: async (id, prNumber) => {
    const res = await fetchWithCredentials(`/api/dashboard/repos/${id}/prs/${prNumber}`);
    if (!res.ok) throw new Error('Failed to fetch PR details');
    return res.json();
  },

  getMemory: async (id) => {
    const res = await fetchWithCredentials(`/api/dashboard/repos/${id}/memory`);
    if (!res.ok) throw new Error('Failed to fetch memory');
    return res.json();
  },

  retireMemory: async (id, guardId) => {
    const res = await fetchWithCredentials(`/api/dashboard/repos/${id}/memory/${guardId}/retire`, { method: 'POST' });
    if (!res.ok) throw new Error(res.status === 403 ? 'Only an admin of the repository can do this.' : 'Could not retire this entry.');
  }
};
