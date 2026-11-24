import sys
import onnxruntime as ort

for path in sys.argv[1:]:
    s = ort.InferenceSession(path, providers=["CPUExecutionProvider"])
    print(path)
    for i in s.get_inputs():
        print("  in ", i.name, i.shape, i.type)
    for o in s.get_outputs():
        print("  out", o.name, o.shape, o.type)
    meta = s.get_modelmeta()
    print("  meta", meta.producer_name, dict(meta.custom_metadata_map))
