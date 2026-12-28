import { generatedOptions, generatedQuery, openApiV1, typed } from './shared';
import type { AxiosRequestConfig } from './shared';
import type {
  BtwDelegation,
  BtwDelegationEvent,
  BtwWorkSession,
  BtwWorkSessionsEnvelope,
  ListBtwWorkSessionsData,
} from '../generated/openapi-v1';

type BtwWorkSessionsQuery = NonNullable<ListBtwWorkSessionsData['query']>;

const WORK_SESSION_QUERY_KEYS = new Set(['summary', 'config_id', 'session_id']);

export type { BtwDelegation, BtwDelegationEvent, BtwWorkSession };
export type BtwWorkSessionsPayload = BtwWorkSessionsEnvelope['data'];

function hasWorkSessionQuery(value: object) {
  return Object.keys(value).some((key) => WORK_SESSION_QUERY_KEYS.has(key));
}

function listWorkSessions(
  requestConfig?: AxiosRequestConfig,
): ReturnType<typeof typed<BtwWorkSessionsPayload>>;
function listWorkSessions(
  params: BtwWorkSessionsQuery,
  requestConfig?: AxiosRequestConfig,
): ReturnType<typeof typed<BtwWorkSessionsPayload>>;
function listWorkSessions(
  paramsOrConfig?: BtwWorkSessionsQuery | AxiosRequestConfig,
  requestConfig?: AxiosRequestConfig,
) {
  const params =
    paramsOrConfig && hasWorkSessionQuery(paramsOrConfig)
      ? (paramsOrConfig as BtwWorkSessionsQuery)
      : undefined;
  const options =
    requestConfig ??
    (params ? undefined : (paramsOrConfig as AxiosRequestConfig));
  return typed<BtwWorkSessionsPayload>(
    openApiV1.listBtwWorkSessions(
      generatedOptions({ query: generatedQuery(params) }, options),
    ),
  );
}

export const btwApi = { listWorkSessions };
