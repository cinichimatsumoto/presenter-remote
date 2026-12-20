"""Draws the app icon (blue rounded square with a white play triangle) as icon.png, icon.ico and icon.icns."""
from PIL import Image, ImageDraw

S = 1024
img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(img)
d.rounded_rectangle((64, 64, S - 64, S - 64), 230, fill=(31, 111, 235, 255))
d.polygon([(400, 290), (400, 734), (740, 512)], fill=(255, 255, 255, 255))
img.save("icon.png")
img.save("icon.ico", sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
img.save("icon.icns")
