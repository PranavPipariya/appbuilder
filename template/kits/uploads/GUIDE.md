## Kit: uploads (S3 API, presigned URLs)

Env (already set in dev): `S3_ENDPOINT`, `S3_PUBLIC_ENDPOINT`, `S3_BUCKET`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, `S3_REGION`.
One code path everywhere: `@aws-sdk/client-s3` + `@aws-sdk/s3-request-presigner` with `forcePathStyle: true`.

Rules:
- Store a row per upload (`upload` table: id, owner_id → user.id cascade, key, filename, content_type, size, created_at).
- Object keys are `${ownerId}/${uploadId}`; never trust a key from the client.
- `POST /api/uploads` (signed in) validates type/size with zod, inserts the row, returns `{ id, uploadUrl }` (presigned PUT, 5 min).
- `GET /api/uploads/[id]` loads the row, returns 404 unless `row.ownerId === session.user.id`, then redirects to a presigned GET (5 min).
- Never make the bucket public. Create the bucket on first use if missing (`CreateBucketCommand`, ignore "already owned").

```ts
// src/lib/storage.ts
import { S3Client, PutObjectCommand, GetObjectCommand, CreateBucketCommand } from "@aws-sdk/client-s3";
import { getSignedUrl } from "@aws-sdk/s3-request-presigner";
// WHEN_REQUIRED: the SDK otherwise adds checksum params to presigned URLs that S3-compatible stores reject.
const cfg = { region: process.env.S3_REGION ?? "us-east-1", forcePathStyle: true,
  requestChecksumCalculation: "WHEN_REQUIRED" as const, responseChecksumValidation: "WHEN_REQUIRED" as const,
  credentials: { accessKeyId: process.env.S3_ACCESS_KEY_ID!, secretAccessKey: process.env.S3_SECRET_ACCESS_KEY! } };
const internal = new S3Client({ ...cfg, endpoint: process.env.S3_ENDPOINT });
const publicSigner = new S3Client({ ...cfg, endpoint: process.env.S3_PUBLIC_ENDPOINT ?? process.env.S3_ENDPOINT });
const Bucket = process.env.S3_BUCKET!;
export async function ensureBucket() { try { await internal.send(new CreateBucketCommand({ Bucket })); } catch {} }
export const putUrl = (Key: string, ContentType: string) => getSignedUrl(publicSigner, new PutObjectCommand({ Bucket, Key, ContentType }), { expiresIn: 300 });
export const getUrl = (Key: string) => getSignedUrl(publicSigner, new GetObjectCommand({ Bucket, Key }), { expiresIn: 300 });
```

Verification recipe (check author): upload a small file through the UI (or `request.put(uploadUrl)`), assert the `upload` row exists via `DB_RO_URL`, download through `GET /api/uploads/[id]` and compare bytes, then as a second user `GET /api/uploads/[id]` must be 404 and signed out must be 401.
