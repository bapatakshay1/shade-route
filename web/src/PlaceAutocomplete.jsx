import { useEffect, useRef, useState } from 'react'
import { useMapsLibrary } from '@vis.gl/react-google-maps'

export function PlaceAutocomplete({ onPlaceSelect, placeholder }) {
  const [autocomplete, setAutocomplete] = useState(null)
  const inputRef = useRef(null)
  const placesLib = useMapsLibrary('places')

  useEffect(() => {
    if (!placesLib || !inputRef.current) return
    const instance = new placesLib.Autocomplete(inputRef.current, {
      fields: ['geometry', 'name', 'formatted_address'],
    })
    setAutocomplete(instance)
  }, [placesLib])

  useEffect(() => {
    if (!autocomplete) return
    const listener = autocomplete.addListener('place_changed', () => {
      onPlaceSelect(autocomplete.getPlace())
    })
    return () => listener.remove()
  }, [autocomplete, onPlaceSelect])

  return <input ref={inputRef} placeholder={placeholder} className="place-input" />
}
