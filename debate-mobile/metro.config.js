// Expo's default config, plus the debug ids that tie Sentry's stack traces to source maps.
const { getSentryExpoConfig } = require('@sentry/react-native/metro');

module.exports = getSentryExpoConfig(__dirname);
