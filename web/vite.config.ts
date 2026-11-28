import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import { privateRackDocument } from './private-rack-build'

export default defineConfig({
  plugins: [react(), privateRackDocument()],
})
