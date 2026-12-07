# 归档范围与安全检查

本仓库是源码归档，不是数据备份。原始录制和转换成品必须留在受控存储中，并通过独立备份策略管理。

上传前检查：

```bash
rg -n --hidden --glob '!.git/**' --glob '!*.png' --glob '!*.jpg' --glob '!*.mp4' \
  'BEGIN .*PRIVATE|MINIO_SECRET_KEY=[^$<]|VLN_ROBOT_PASSWORD=[^$<]|sshpass|api[_-]?token' .
find . -type f \( -name '*.mcap' -o -name '*.db3' -o -name '*.mp4' -o -name '*.sqlite3' -o -name '*.pem' \) -print
```

命令必须没有真实密钥、私钥、密码或数据文件后才能提交。测试中的 `test-secret` 只属于 mock fixture，不得替换成真实值。
