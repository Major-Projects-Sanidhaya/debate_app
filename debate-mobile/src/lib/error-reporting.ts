// Error reports to Sentry. Off unless SENTRY_DSN was set at build time (app.config.js).
import * as Sentry from '@sentry/react-native';
import Constants from 'expo-constants';

import { createRepeatFilter, scrubEvent } from '@/lib/scrub-event';
import { useSessionStore } from '@/state/session-store';

const dsn: unknown = Constants.expoConfig?.extra?.sentryDsn;

if (typeof dsn === 'string' && dsn) {
  const isNew = createRepeatFilter();
  Sentry.init({
    dsn,
    release: `debate-mobile@${Constants.expoConfig?.version}`,
    environment: __DEV__ ? 'development' : 'production',
    // The native SDK sends crashes itself, past beforeSend, with an installation id
    // and a hash of the device's vendor id. Reports must not identify a device.
    enableNative: false,
    enableAutoSessionTracking: false,
    sendDefaultPii: false,
    maxBreadcrumbs: 0,
    sendClientReports: false,
    beforeSend: (event, hint) => {
      const scrubbed = scrubEvent(event, hint.originalException);
      return isNew(scrubbed) ? scrubbed : null;
    },
  });
  useSessionStore.subscribe((s) => Sentry.setTag('match_id', s.match?.match_id));
}
