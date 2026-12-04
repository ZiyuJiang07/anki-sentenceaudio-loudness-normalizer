此目录由插件用于保存用户数据。
升级插件时 Anki 会保留 user_files 中已有内容。

插件会创建：
- profiles/ 下按 Anki 媒体目录保存原始备份、处理记录和还原锁
- legacy_backup_profile.txt 记录旧版备份关联到的 Profile

关联旧版备份的 Profile 继续使用 original_sentence_audio/ 作为主要备份目录。
先前测试版在 profiles/ 保存的备份仍可从备份设置还原。
