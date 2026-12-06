"""Rectify a calibrated camera view before archiving it as a JPEG."""
from io import BytesIO

import numpy as np
from PIL import Image


def screen_crop(jpeg, calibration):
    with Image.open(BytesIO(jpeg)) as image:
        if list(image.size) != calibration["input_size"]:
            raise ValueError(f"camera size {image.size} differs from screen calibration")
        width, height = calibration["output_size"]
        output = [(0, 0), (width, 0), (width, height), (0, height)]
        # Pillow samples the source for each output coordinate.
        rows = []
        values = []
        for (x, y), (u, v) in zip(output, calibration["corners"], strict=True):
            rows.append([x, y, 1, 0, 0, 0, -u*x, -u*y])
            rows.append([0, 0, 0, x, y, 1, -v*x, -v*y])
            values.extend((u, v))
        coefficients = np.linalg.solve(rows, values)
        screen = image.transform((width, height), Image.Transform.PERSPECTIVE,
                                 coefficients, Image.Resampling.BICUBIC)
        result = BytesIO()
        screen.save(result, "JPEG", quality=90)
        return result.getvalue()
