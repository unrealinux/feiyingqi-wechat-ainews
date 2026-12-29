# baoyu-image-gen Preferences (Project)

## Default provider
provider: agnes   # DASHSCOPE_API_KEY 为空，本机唯一可用的是 AGNES_API_KEY

## Defaults
aspect_ratio: "16:9"
quality: 2k

## 本机必带环境变量（与 config.yaml 的 agnes 段一致）
# 脚本默认走 apihub.agnes-ai.com + agnes-image-2.1-flash 会超时，必须覆盖：
export AGNES_BASE_URL="https://api.agnes-ai.cn/v1"
export AGNES_IMAGE_MODEL="agnes-image-2.5-flash"
