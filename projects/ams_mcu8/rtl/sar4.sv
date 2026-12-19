// Complete ADC digital controller; analog leaves are hardened separately.
module sar4(input wire clk, rst_n, start, cmp,
            output reg busy, done, ready, sample,
            output reg [3:0] trial, data);
    localparam IDLE=0, ACQUIRE=1, SETTLE=2, COMPARE=3, CAPTURE=4;
    reg [2:0] state;
    reg [6:0] wait_count;
    reg [1:0] bit_index;
    reg [13:0] startup_count;
    reg cmp_meta, cmp_sync;
    wire [3:0] mask=4'b0001 << bit_index;
    wire [3:0] decided=cmp_sync ? trial : trial & ~mask;
    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            state<=IDLE; wait_count<=0; bit_index<=0; startup_count<=0;
            busy<=0; done<=0; ready<=0; sample<=0; trial<=0; data<=0;
            cmp_meta<=0; cmp_sync<=0;
        end else begin
            cmp_meta<=cmp; cmp_sync<=cmp_meta;
            if (!ready) begin
                if (startup_count==14'd9999) ready<=1;
                else startup_count<=startup_count+1'b1;
            end
            case(state)
              IDLE: if(start && ready) begin
                  busy<=1; done<=0; sample<=1; wait_count<=0; state<=ACQUIRE;
              end
              ACQUIRE: if(wait_count==31) begin
                  sample<=0; trial<=8; bit_index<=3; wait_count<=0; state<=SETTLE;
              end else wait_count<=wait_count+1'b1;
              SETTLE: if(wait_count==127) begin wait_count<=0; state<=COMPARE; end
                      else wait_count<=wait_count+1'b1;
              COMPARE: if(wait_count==7) begin wait_count<=0; state<=CAPTURE; end
                       else wait_count<=wait_count+1'b1;
              CAPTURE: if(wait_count==1) begin
                  wait_count<=0;
                  if(bit_index==0) begin
                      trial<=decided; data<=decided; busy<=0; done<=1; state<=IDLE;
                  end else begin
                      trial<=decided | (4'b0001 << (bit_index-1'b1));
                      bit_index<=bit_index-1'b1; state<=SETTLE;
                  end
              end else wait_count<=wait_count+1'b1;
              default: begin state<=IDLE;busy<=0;sample<=0;done<=0;end
            endcase
        end
    end
endmodule
