# Third-party notices

The Bicep in this folder is adapted from the official Microsoft Foundry samples.

- Source: https://github.com/microsoft-foundry/foundry-samples
- Pinned commit: `dc0acb9218fa6ccd5beeb54413f4d4a29fee0cf3`
- Files adapted:
  - `infrastructure/infrastructure-setup-bicep/40-basic-agent-setup/main.bicep` -> `account.bicep` (public mode)
  - `infrastructure/infrastructure-setup-bicep/11-private-network-basic-vnet/modules-network-secured/ai-account-identity.bicep` -> `account.bicep` (private mode)
  - `infrastructure/infrastructure-setup-bicep/11-private-network-basic-vnet/modules-network-secured/private-endpoint-and-dns.bicep` -> `private-endpoint-and-dns.bicep`

Each adapted file carries an attribution header. The upstream license applies to the adapted portions:

```
MIT License

Copyright (c) 2025 Microsoft Corporation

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
