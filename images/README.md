# Character expression images

Lily's frames live in `images/lily/`. The folder is currently empty on purpose:
there is no Lily frame set yet, so the image system stays off. Dropping frames
back into this folder turns it on again; no code change is needed.

Broadcast anime screenshots (episode frames) are preferred, because a character always looks like the character on screen. A clean single-character illustration is also accepted when no usable frame exists, but it must show the same character, one person only, and carry no text, watermark, signature or subtitle.

Each frame is square, at least 512 pixels on a side, cropped around the face with the whole head inside the frame and some air on every side. The manifest describes the expression in Thai.

Put expression images in `images/lily/`. Optionally add a `manifest.json` in that folder with `"filename": "short usage description"` entries. Supported formats: JPG, JPEG, PNG, WebP, and GIF. Lily can only select and send images from her own folder.
