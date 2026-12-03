import '../../web/src/assets/rack.css'
import { createRoot } from 'react-dom/client'
import { ContributionBars } from '../../web/src/ContributionBars'
import { Count, ExactValue, LocalTime, Money } from '../../web/src/ExactValue'

const root = createRoot(document.querySelector('main')!)
let frames = 30
function render() {
  root.render(<>
    <Money value="0.005280000000" /><Count value={1234567} />
    <button onClick={() => { document.title = 'opened' }}><LocalTime value="invalid" /></button>
    <ContributionBars values={{ bias: '-0.0000000222' }} />
    <ExactValue raw={() => String(frames)}>Frames</ExactValue>
    <button onClick={() => { frames++; render() }}>Next sample</button>
  </>)
}
render()
