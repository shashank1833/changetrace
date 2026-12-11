import path from 'node:path'
import { defineConfig, devices } from '@playwright/test'

const backendPythonPath = ['backend', 'backend/apps/api', 'backend/packages/schemas'].join(path.delimiter)

export default defineConfig({
  testDir: '../backend/tests/e2e',
  timeout: 45_000,
  use: { baseURL: 'http://127.0.0.1:5187', trace: 'on-first-retry' },
  projects: [{ name: 'chromium', use: { ...devices['Desktop Chrome'] } }],
  webServer: [
    {
      command:
        'python -c "import pathlib; p = pathlib.Path(\'.changetrace/e2e.db\'); p.parent.mkdir(parents=True, exist_ok=True); p.unlink(missing_ok=True)" && python -m uvicorn changetrace_api.main:app --app-dir backend/apps/api --host 127.0.0.1 --port 8017',
      cwd: '..',
      url: 'http://127.0.0.1:8017/health',
      reuseExistingServer: false,
      env: {
        CHANGETRACE_LOCAL_REPOSITORY_ROOT: '.',
        CHANGETRACE_DATABASE_URL: 'sqlite:///./.changetrace/e2e.db',
        PYTHONPATH: backendPythonPath,
      },
    },
    {
      command: 'npm run dev -- --host 127.0.0.1 --port 5187',
      url: 'http://127.0.0.1:5187',
      reuseExistingServer: false,
      env: { VITE_API_PROXY: 'http://127.0.0.1:8017', VITE_PORT: '5187' },
    },
  ],
})
