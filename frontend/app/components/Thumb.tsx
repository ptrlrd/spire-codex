"use client";

import { useEffect, useRef, useState, type ImgHTMLAttributes } from "react";
import { imageUrl, thumbUrl } from "@/lib/image-url";

export default function Thumb({
  src,
  onError,
  alt = "",
  ...rest
}: Omit<ImgHTMLAttributes<HTMLImageElement>, "src"> & {
  src: string | null | undefined;
}) {
  const thumb = thumbUrl(src);
  const full = imageUrl(src);
  const [failed, setFailed] = useState("");
  const useFull = thumb === full || failed === thumb;
  const ref = useRef<HTMLImageElement>(null);
  useEffect(() => {
    const el = ref.current;
    if (el?.complete && el.naturalWidth === 0 && el.getAttribute("src")) {
      el.dispatchEvent(new Event("error"));
    }
  }, [thumb]);
  return (
    // eslint-disable-next-line @next/next/no-img-element
    <img
      ref={ref}
      {...rest}
      alt={alt}
      src={useFull ? full : thumb}
      onError={(e) => {
        if (useFull) onError?.(e);
        else setFailed(thumb);
      }}
    />
  );
}
