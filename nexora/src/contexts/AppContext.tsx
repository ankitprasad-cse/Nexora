import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useState,
  type ReactNode,
} from 'react';
import { checkBackendHealth } from '../lib/api';
import type { ApiError, HealthResponse } from '../types/api';

export interface BackendStatus {
  loading: boolean;
  connected: boolean;
  lastChecked: string | null;
  data?: HealthResponse;
  error?: ApiError;
}

interface AppContextValue {
  backendStatus: BackendStatus;
  refreshBackendStatus: () => Promise<void>;
  activeWorkspaceId: string | null;
  setActiveWorkspaceId: (id: string | null) => void;
  mobileNavOpen: boolean;
  setMobileNavOpen: (open: boolean) => void;
}

const AppContext = createContext<AppContextValue | null>(null);

export function AppProvider({ children }: { children: ReactNode }) {
  const [backendStatus, setBackendStatus] = useState<BackendStatus>({
    loading: true,
    connected: false,
    lastChecked: null,
  });
  const [activeWorkspaceId, setActiveWorkspaceId] = useState<string | null>(null);
  const [mobileNavOpen, setMobileNavOpen] = useState(false);

  const refreshBackendStatus = useCallback(async () => {
    setBackendStatus((prev) => ({ ...prev, loading: true }));
    const result = await checkBackendHealth();
    setBackendStatus({
      loading: false,
      connected: result.connected,
      lastChecked: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }),
      data: result.data,
      error: result.error,
    });
  }, []);

  useEffect(() => {
    void refreshBackendStatus();
  }, [refreshBackendStatus]);

  return (
    <AppContext.Provider
      value={{
        backendStatus,
        refreshBackendStatus,
        activeWorkspaceId,
        setActiveWorkspaceId,
        mobileNavOpen,
        setMobileNavOpen,
      }}
    >
      {children}
    </AppContext.Provider>
  );
}

export function useApp(): AppContextValue {
  const ctx = useContext(AppContext);
  if (!ctx) {
    throw new Error('useApp must be used inside AppProvider.');
  }
  return ctx;
}
