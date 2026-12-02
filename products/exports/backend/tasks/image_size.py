import io

from PIL import Image, ImageOps

from posthog.dataclasses import frozen


@frozen
class PngBand:
    content: bytes
    full_width: int
    full_height: int


class CropOutsideImageError(ValueError):
    def __init__(self, image_height: int) -> None:
        super().__init__(f"Crop starts below the image, which is {image_height}px tall")
        self.image_height = image_height


def crop_png_band(content: bytes, top: int, height: int) -> PngBand:
    with Image.open(io.BytesIO(content)) as image:
        if top >= image.height:
            raise CropOutsideImageError(image.height)
        band = image.crop((0, top, image.width, min(top + height, image.height)))
        output = io.BytesIO()
        band.save(output, format="PNG")
        return PngBand(content=output.getvalue(), full_width=image.width, full_height=image.height)


def fit_image_to_size(path: str, width: int | None, height: int | None) -> None:
    if width is None and height is None:
        return
    if width is not None and not 320 <= width <= 4000:
        raise ValueError("Invalid image width")
    if height is not None and not 200 <= height <= 5000:
        raise ValueError("Invalid image height")
    with Image.open(path) as image:
        if width is None:
            assert height is not None
            width = max(1, min(4000, round(image.width * height / image.height)))
        if height is None:
            height = max(1, min(5000, round(image.height * width / image.width)))
        fitted = ImageOps.contain(image, (width, height), Image.Resampling.LANCZOS)
        output = Image.new("RGBA", (width, height), image.crop((0, 0, 1, 1)).convert("RGBA").getpixel((0, 0)))
        output.paste(fitted, ((width - fitted.width) // 2, (height - fitted.height) // 2))
        output.save(path, format="PNG")
