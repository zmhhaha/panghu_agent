import {readLearningResponse} from './learning-libraries.mjs';
import {createIntentKeys} from './model.mjs';

export function createSoundRequest(token) {
  const intents = createIntentKeys();
  return async (path, body, {includeRequestId = true} = {}) => {
    const headers = {Accept: 'application/json'};
    const options = {credentials: 'same-origin', redirect: 'manual', cache: 'no-store', headers};
    if (body) {
      const requestId = intents.get('POST', path, body);
      Object.assign(headers, {'Content-Type': 'application/json', 'X-CSRF-Token': token, 'Idempotency-Key': requestId});
      options.method = 'POST';
      options.body = JSON.stringify(includeRequestId ? {...body, request_id: requestId} : body);
    }
    const response = await fetch(path, options).catch(() => {
      throw new Error('未能连接声音学习库，请检查网络后重试。');
    });
    const result = await readLearningResponse(response);
    if (body) intents.complete('POST', path, body);
    return result;
  };
}
