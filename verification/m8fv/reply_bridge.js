([name, snapshot, scope, observation, height, width]) => {
  document.body.replaceChildren()
  window.loads = 0
  const frame = document.createElement('iframe')
  frame.style.cssText = `height:${height}px;width:${width}px`
  const remote = new URL(location.origin)
  remote.hostname = 'rack.localhost'
  remote.search = new URLSearchParams({rack_module: name, conversation_mode: 'stack', rack_host: location.origin})
  frame.src = remote
  window.onmessage = event => {
    if (event.source !== frame.contentWindow || event.data.type !== 'nocturne.rack.ready') return
    const {port1, port2} = new MessageChannel()
    window.port = port1
    port1.onmessage = ({data: message}) => {
      if (message.type === 'selection') return
      let result = null
      switch (message.action?.type) {
        case 'queue.load':
          window.loads++
          window.rejectQueue = () => port1.postMessage({
            type: 'error', request_id: message.request_id, public_message: 'Queue offline',
          })
          return
        case 'rack.scope.get':
          result = scope
          break
        case 'symphony.context':
          result = {workers: [{worker_id: 'w', attempt_id: 'attempt-1', stage: 'completion', observation}]}
          break
        case 'context.sources':
          result = {delegates: {}, runs: Object.keys(snapshot.threads).map(id =>
            ({symphony_id: id, objective: 'Review', state: 'completed'}))}
          break
      }
      if (message.type === 'query') {
        result = {data: message.request.resource === 'visualization' ? {
          agents: [{id: 'worker', thread_id: 'first', label: 'Reviewer', parent_id: 'root',
            root: '/project', location: '/project', run_id: 'run-12345678', state: 'stopped', outcome: 'fail',
            waiting_since: null, touched_files: []}],
          projects: [{root: '/project', nodes: [{path: '.', kind: 'directory', bytes: 0}], errors: []}],
          errors: [], timeline: [], trails: {}, as_of: '2026-01-01T00:00:00Z',
        } : observation}
      }
      port1.postMessage({type: 'response', request_id: message.request_id, result})
    }
    frame.contentWindow.postMessage({
      type: 'nocturne.rack.connect', manifest: {id: name}, theme: 'neo-noir', snapshot,
      selection: null, colorway: null,
    }, remote.origin, [port2])
  }
  document.body.append(frame)
}
