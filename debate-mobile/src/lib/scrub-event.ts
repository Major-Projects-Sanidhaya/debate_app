// What a Sentry report may contain. It is rebuilt from a short list of fields, so
// whatever the SDK adds is left out by default. Error messages are dropped too: a
// JSON error, for one, quotes the text it could not parse. Plain module, tested in Node.
import type { ErrorEvent, Exception } from '@sentry/react-native';

const UUID = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/;

function scrubException({ type, mechanism, stacktrace }: Exception): Exception {
  return {
    type,
    ...(mechanism ? { mechanism: { type: mechanism.type, handled: mechanism.handled } } : {}),
    stacktrace: {
      frames: (stacktrace?.frames ?? []).map((f) => ({
        filename: f.filename,
        function: f.function,
        lineno: f.lineno,
        colno: f.colno,
        in_app: f.in_app,
      })),
    },
  };
}

export function scrubEvent(event: ErrorEvent, originalException?: unknown): ErrorEvent {
  const matchId = event.tags?.match_id;
  const status = (originalException as { status?: unknown } | null | undefined)?.status;
  return {
    type: undefined,
    event_id: event.event_id,
    timestamp: event.timestamp,
    level: event.level,
    platform: event.platform,
    release: event.release,
    environment: event.environment,
    // Ties stack traces to uploaded source maps.
    ...(event.debug_meta ? { debug_meta: event.debug_meta } : {}),
    tags: {
      service: 'debate-mobile',
      ...(typeof matchId === 'string' && UUID.test(matchId) ? { match_id: matchId } : {}),
      ...(typeof status === 'number' ? { http_status: status } : {}),
    },
    ...(event.exception?.values
      ? { exception: { values: event.exception.values.map(scrubException) } }
      : { message: 'error without exception' }),
  };
}

/** Lets each error through once per app start: the free plan has 5,000 a month. */
export function createRepeatFilter(max = 20) {
  const seen = new Set<string>();
  return (event: ErrorEvent): boolean => {
    const error = event.exception?.values?.at(-1);
    const frame = error?.stacktrace?.frames?.at(-1);
    const key = [error?.type, frame?.filename, frame?.lineno, frame?.colno].join('|');
    if (seen.has(key) || seen.size >= max) return false;
    seen.add(key);
    return true;
  };
}
