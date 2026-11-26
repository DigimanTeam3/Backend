from pydantic import BaseModel


class UploadResult(BaseModel):
    url: str  # 다른 API(image, profile_image, user_image)에 그대로 넣는 값
    content_type: str
    size: int
