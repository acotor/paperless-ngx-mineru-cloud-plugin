# Third-Party Notices

This project (`paperless-ngx-mineru-cloud-plugin`) is licensed under the MIT License (see [LICENSE](LICENSE)).

## Open-Source Code Acknowledgments

Parts of the invisible PDF text-layer geometry (`src/paperless_mineru_cloud/textlayer.py`) and MinerU layout extraction patterns (`src/paperless_mineru_cloud/result_parser.py`) were informed by and adapted from **`paperless-ngx-mineru-plugin`** (`https://github.com/Pacman1984/paperless-ngx-mineru-plugin`), which is distributed under the MIT License:

```text
MIT License

Copyright (c) 2026 paperless-mineru contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## Runtime Dependencies & Host Components (Not Bundled)

This package does not bundle third-party binaries, fonts, or Paperless-ngx source code inside its source distribution or wheel. When installed into a Paperless-ngx 3.x environment, it interfaces at runtime with the following separately licensed components:

- **Paperless-ngx** (`GPL-3.0`): Plugin host discovered via the `paperless_ngx.parsers` entry point. This plugin is distributed independently under the MIT License; if you build and redistribute a combined container image containing Paperless-ngx and this plugin, the combined image must comply with the GPL-3.0 license.
- **httpx** (`BSD-3-Clause`): HTTP client used to call the official MinerU Cloud API.
- **pikepdf** (`MPL-2.0`): PDF inspection, chunking, and text-layer stream writing.
- **OCRmyPDF** (`MPL-2.0`, optional): Used at runtime when present in the host environment for PDF/A conversion (`ocr_engine="none"`) and runtime access to `ocrmypdf.data/Occulta.ttf` (the font file is not copied into or redistributed by this package).
- **pdfminer.six** (`MIT`, optional): Used at runtime when present for per-page embedded text and garbled-text detection.
- **Pillow** (`MIT-CMU`, optional) & **img2pdf** (`LGPL-3.0-or-later`, optional): Used at runtime via Python API when present in the host environment to normalize raster images (EXIF rotation, alpha flattening, multi-page TIFF) into temporary PDFs for OCR and searchable PDF/A archiving.
- **pillow-heif** (`BSD-3-Clause`, wrapping `libheif` under `LGPL-3.0`, optional): Used at runtime when present in the host environment to decode `image/heic` inputs (not bundled).
