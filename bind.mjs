import { startQrConnect } from '@tencent-connect/qqbot-connector';
import QRCode from 'qrcode';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

// 路径可经环境变量配置：QQ_DATA_DIR（默认 ~/qq-bot-data）、QQ_QR_PNG（二维码图片输出）
const dataDir = process.env.QQ_DATA_DIR || path.join(os.homedir(), 'qq-bot-data');
const qrPng = process.env.QQ_QR_PNG || path.join(dataDir, 'qq-login-qr.png');
const statusFile = path.join(dataDir, 'bind-status.txt');
const credFile = path.join(dataDir, 'credentials.json');
fs.mkdirSync(dataDir, { recursive: true, mode: 0o700 });

function setStatus(s) { fs.writeFileSync(statusFile, s + '\n', { mode: 0o600 }); }

setStatus('STARTING');
const stop = startQrConnect({
  async onQrDisplayed(url) {
    await QRCode.toFile(qrPng, url, { width: 640, margin: 2 });
    setStatus('QR_READY ' + new Date().toISOString());
    console.log('QR_READY');
  },
  onQrExpired() {
    setStatus('QR_EXPIRED_REFRESHING ' + new Date().toISOString());
    console.log('QR_EXPIRED_REFRESHING');
  },
  onSuccess(credentials) {
    const { appId, appSecret } = credentials[0];
    fs.writeFileSync(credFile, JSON.stringify({ app_id: appId, app_secret: appSecret }), { mode: 0o600 });
    fs.chmodSync(credFile, 0o600);
    setStatus('BIND_OK ' + new Date().toISOString());
    console.log('BIND_OK');
    process.exit(0);
  },
  onFailure(err) {
    setStatus('BIND_FAIL ' + err.message);
    console.log('BIND_FAIL', err.message);
    process.exit(1);
  },
}, { displayQrCodeToConsole: false });

setTimeout(() => { setStatus('BIND_TIMEOUT'); stop(); process.exit(2); }, 15 * 60 * 1000);
