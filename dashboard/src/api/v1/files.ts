import { formDataUploadFile, openApiV1, typed } from './shared';
import type { AxiosResponse, ChatChunkUploadRequest } from './shared';
import type { OpenConfig, UploadedFileData } from './types';

export const fileApi = {
  upload(formData: FormData, signal?: AbortSignal) {
    return typed<UploadedFileData>(
      openApiV1.uploadFile({
        body: { file: formDataUploadFile(formData) },
        signal,
      }),
    );
  },
  initUpload(payload: {
    filename: string;
    total_size: number;
    content_type?: string;
  }) {
    return typed<OpenConfig>(openApiV1.initFileUpload({ body: payload }));
  },
  uploadChunk(payload: {
    upload_id: string;
    chunk_index: number;
    chunk: Blob;
  }) {
    const body: ChatChunkUploadRequest = {
      upload_id: payload.upload_id,
      chunk_index: payload.chunk_index,
      chunk: payload.chunk,
    };
    return typed<OpenConfig>(openApiV1.uploadFileChunk({ body }));
  },
  completeUpload(payload: { upload_id: string }) {
    return typed<OpenConfig>(openApiV1.completeFileUpload({ body: payload }));
  },
  abortUpload(payload: { upload_id: string }) {
    return typed<OpenConfig>(openApiV1.abortFileUpload({ body: payload }));
  },
  statusUpload(payload: { upload_id: string }) {
    return typed<OpenConfig>(openApiV1.statusFileUpload({ body: payload }));
  },
  getByName(filename: string) {
    return openApiV1.getFileByName({
      query: { filename },
      responseType: 'blob',
    }) as Promise<AxiosResponse<Blob>>;
  },
  byNameUrl(filename: string) {
    return `/api/v1/files/content?filename=${encodeURIComponent(filename)}`;
  },
  deleteAttachment(attachmentId: string) {
    return typed<{ attachment_id: string }>(
      openApiV1.deleteAttachment({
        path: { attachment_id: attachmentId },
      }),
    );
  },
  contentUrl(attachmentId: string) {
    return `/api/v1/files/${encodeURIComponent(attachmentId)}/content`;
  },
  tokenUrl(fileToken: string) {
    return `/api/v1/files/tokens/${encodeURIComponent(fileToken)}`;
  },
};
