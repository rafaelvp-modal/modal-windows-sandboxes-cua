import { safeLink } from '../runs'
import type { Flight } from '../types'
import { Icon } from './Icon'

const stops = (n: number) => (n === 0 ? 'Direct' : n === 1 ? '1 stop' : `${n} stops`)

export function Results({ flights }: { flights: Flight[] }) {
  return (
    <div className="results" role="region" aria-label="Flights" tabIndex={0}>
      <table>
        <thead>
          <tr>
            <th scope="col">Airline</th>
            <th scope="col">Times</th>
            <th scope="col">Stops</th>
            <th scope="col" className="num">
              Price
            </th>
            <th scope="col">
              <span className="sr-only">Link</span>
            </th>
          </tr>
        </thead>
        <tbody>
          {flights.map((f, i) => {
            const href = safeLink(f.link)
            return (
              <tr key={i}>
                <th scope="row">{f.airline}</th>
                <td className="nowrap">
                  {f.departure} – {f.arrival}
                </td>
                <td className="nowrap">{stops(f.stops)}</td>
                <td className="num price">{f.price}</td>
                <td className="link-cell">
                  {href && (
                    <a href={href} target="_blank" rel="noopener noreferrer" aria-label={`Open ${f.airline}, ${f.price}`}>
                      <Icon name="external" />
                    </a>
                  )}
                </td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}
