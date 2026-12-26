import {
  createContext,
  useContext,
  useEffect,
  useMemo,
  type ReactNode,
} from 'react';
import {
  ClerkProvider,
  UserButton,
  useAuth,
  useClerk,
  useUser,
} from '@clerk/clerk-react';
import { setAuthTokenProvider } from '../../lib/api';
import { frontendEnv } from '../../lib/env';

export interface ClerkSessionState {
  isConfigured: boolean;
  isLoaded: boolean;
  isSignedIn: boolean;
  userId: string | null;
  fullName: string | null;
  email: string | null;
  signOut: () => Promise<void>;
}

const DEFAULT_SESSION: ClerkSessionState = {
  isConfigured: false,
  isLoaded: true,
  isSignedIn: false,
  userId: null,
  fullName: null,
  email: null,
  signOut: async () => {},
};

const ClerkSessionContext = createContext<ClerkSessionState>(DEFAULT_SESSION);

function ClerkTokenSync({ children }: { children: ReactNode }) {
  const { isLoaded, isSignedIn, userId, getToken } = useAuth();
  const { user } = useUser();
  const { signOut } = useClerk();

  useEffect(() => {
    setAuthTokenProvider(async () => {
      if (!isSignedIn) return null;
      return getToken();
    });
    return () => {
      setAuthTokenProvider(null);
    };
  }, [getToken, isSignedIn]);

  const value = useMemo<ClerkSessionState>(
    () => ({
      isConfigured: true,
      isLoaded,
      isSignedIn: Boolean(isSignedIn),
      userId: userId ?? null,
      fullName: user?.fullName ?? null,
      email: user?.primaryEmailAddress?.emailAddress ?? null,
      signOut: async () => {
        setAuthTokenProvider(null);
        await signOut({ redirectUrl: '/' });
      },
    }),
    [isLoaded, isSignedIn, userId, user, signOut],
  );

  return (
    <ClerkSessionContext.Provider value={value}>
      {children}
    </ClerkSessionContext.Provider>
  );
}

/**
 * Wraps the app in ClerkProvider only when VITE_CLERK_PUBLISHABLE_KEY is configured.
 * Holds JWT tokens in memory via Axios token provider—never in localStorage.
 */
export function ClerkAuthBridge({ children }: { children: ReactNode }) {
  if (!frontendEnv.isClerkConfigured) {
    return (
      <ClerkSessionContext.Provider value={DEFAULT_SESSION}>
        {children}
      </ClerkSessionContext.Provider>
    );
  }

  return (
    <ClerkProvider
      publishableKey={frontendEnv.clerkPublishableKey}
      afterSignOutUrl="/"
    >
      <ClerkTokenSync>{children}</ClerkTokenSync>
    </ClerkProvider>
  );
}

export function useClerkSession(): ClerkSessionState {
  return useContext(ClerkSessionContext);
}

/** Safe wrapper rendering Clerk's UserButton only when ClerkProvider is active. */
export function ClerkUserButton() {
  const session = useClerkSession();
  if (!session.isConfigured || !session.isSignedIn) {
    return null;
  }
  return <UserButton />;
}
