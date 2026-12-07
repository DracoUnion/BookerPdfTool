import os
import sys

sys.path.insert(0, r'D:\src\BookerPdfTool')

from BookerPdfTool.pdf_ocr import PDFOcrOrchestrator

root = r'D:\dl-annas-freelearn'
fname = os.path.join(root, 'Drag and Inertia Coefficient Data for Cylinders.pdf')

class Args:
    fname = fname
    dpi = 150
    trans = False
    clean = False
    split = False
    split_limit = 3000
    split_overlap = 50
    mkdir = False
    file_threads = 1
    page_threads = 8
    limit = 8000
    text_thres = 20
    img_thres = 0.8
    force_ocr = False

args = Args()
orch = PDFOcrOrchestrator(args)
doc, pdf_data, pdf_hash = orch.load_pdf()
print('pages =', len(doc))

for pno in [0, 5]:
    oxide_page = doc[pno]
    print(f'===== page {pno+1} =====')
    print('width,height =', oxide_page.width, oxide_page.height)
    print('text len =', len(oxide_page.text))

    imgs = oxide_page.images
    print('images type:', type(imgs), 'len:', len(imgs))
    for i, im in enumerate(imgs[:3]):
        print(f'  img[{i}]: {im!r}')
        if isinstance(im, dict):
            for k, v in im.items():
                print(f'    {k} = {v!r}')

    html_false = oxide_page.html(include_images=False)
    print(f'html(False) len={len(html_false)}:')
    print(html_false[:500])
    print()

    html_true = oxide_page.html(include_images=True)
    print(f'html(True) len={len(html_true)}')
    # 找一下图片标记形式
    import re
    for m in re.finditer(r'!\[.*?\]\(.*?\)|<img[^>]*>|data:image[^,]*,', html_true[:2000]):
        print('  marker:', m.group(0)[:200])
    print()
