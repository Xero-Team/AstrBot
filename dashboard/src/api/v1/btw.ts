import { generatedOptions, generatedQuery, openApiV1, typed } from './shared';
import type { AxiosRequestConfig } from './shared';
import type {
  BtwDelegation,
  BtwDelegationEvent,
  BtwWorkSession,
  BtwWorkSessionsEnvelope,
  ListBtwWorkSessionsData,
} from '../generated/openapi-v1';

export type { BtwDelegation, BtwDelegationEvent, BtwWorkSession };
export type BtwWorkSessionsPayload = BtwWorkSessionsEnvelope['data'];

export const btwApi = {
  listWorkSessions(
    params?: ListBtwWorkSessionsData['query'],
    requestConfig?: AxiosRequestConfig,
  ) {
    return typed<BtwWorkSessionsPayload>(
      openApiV1.listBtwWorkSessions(
        generatedOptions({ query: generatedQuery(params) }, requestConfig),
      ),
    );
  },
};
