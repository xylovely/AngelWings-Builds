import { createDecipheriv } from 'node:crypto';

const key = process.env.BUILD_REQUEST_KEY ?? '';
const input = process.env.BUILD_REQUEST ?? '';
if (!/^[a-f0-9]{64}$/.test(key) || !/^[A-Za-z0-9_-]{30,65535}$/.test(input)) {
  process.exit(1);
}
try {
  const request = Buffer.from(input, 'base64url');
  const decipher = createDecipheriv('aes-256-gcm', Buffer.from(key, 'hex'), request.subarray(0, 12));
  decipher.setAAD(Buffer.from('angelwings-draft-build-v1'));
  decipher.setAuthTag(request.subarray(12, 28));
  process.stdout.write(Buffer.concat([decipher.update(request.subarray(28)), decipher.final()]));
} catch {
  process.exitCode = 1;
}
