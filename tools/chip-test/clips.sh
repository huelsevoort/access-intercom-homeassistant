A="-f lavfi -i sine=frequency=300:sample_rate=48000 -c:a aac -b:a 64k -shortest"
X="-c:v libx264 -preset veryfast -profile:v high -bf 0 -refs 1 -g 150 -pix_fmt yuv420p"
ffmpeg -v error -y -f lavfi -i "gradients=s=1200x1600:r=30:d=${1:-30}:speed=0.02,noise=alls=9:allf=t" $A $X -b:v 6M -maxrate 6M -bufsize 6M day.ts &
ffmpeg -v error -y -f lavfi -i "gradients=s=960x1280:r=30:d=${1:-30}:speed=0.02,noise=alls=4:allf=t" $A $X -b:v 1200k -maxrate 1200k -bufsize 1200k medium.ts &
wait
