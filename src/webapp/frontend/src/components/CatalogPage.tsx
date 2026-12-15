import { Dropzone } from "./Dropzone";
import { useApi } from "../context";

export function CatalogPage() {
  const api = useApi();
  return (
    <div>
      <h2>Manufacturer catalog</h2>
      <p className="muted">
        Upload catalog documents (administrators only). Uploaded files are stored for the
        Manufacturer catalog; they are not part of any tender package.
      </p>
      <Dropzone upload={(file, p) => api.uploadCatalog(file, p)} />
    </div>
  );
}
